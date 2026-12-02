"""Bounded landing continuation from native proof, never from elapsed leases alone.

Schedules live in immutable attempt rows and their journal snapshots. Admission
requests, acceptance metadata and original authority remain unchanged.
"""

from datetime import timedelta
import json
import logging

from .database import StorageError
from .graph import GraphStore
from .job_history import record

SCHEMA = 'agentos.landing-continuation.v1'
WAIT_SECONDS = 30
MAX_ATTEMPTS = 64
DEADLINE_SECONDS = 24 * 60 * 60
LOG = logging.getLogger(__name__)
#: Refusals that mean "not yet"; any other refusal is reported once per job.
QUIET_REFUSALS = frozenset({'storage.landing_outcome_unsettled', 'storage.landing_reconciliation_ineligible'})
_reported = set()

# Materialize current qualifying land jobs before probing acceptance evidence.
# OFFSET 0 keeps the journal lookup correlated, even with stale statistics.
RECOVERY_QUERY = """WITH candidates AS MATERIALIZED (
 SELECT j.workspace_id,j.project_id,j.id,j.version,j.accepted_at
 FROM job_attempts a JOIN jobs j ON j.workspace_id=a.workspace_id
 AND j.id=a.job_id AND j.current_attempt=a.attempt
 WHERE a.workspace_id=%s AND a.project_id=%s AND a.status='error'
 AND a.error_code='worker_outcome_unknown' AND j.project_id=a.project_id AND j.kind='land'
)
SELECT j.id,j.version FROM candidates j WHERE EXISTS (
 SELECT 1 FROM journal e WHERE e.workspace_id=j.workspace_id AND e.project_id=j.project_id
 AND e.stream='job:'||j.id AND e.kind='job.accepted' AND e.principal_id=%s OFFSET 0
) ORDER BY j.accepted_at,j.id LIMIT 100"""


def schedule(reason):
    try:
        value = json.loads(reason or '{}')
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) and value.get('schema') == SCHEMA else None


def require_due(conn, scope, project, job_id):
    """All native claim entry points obey the same durable wake-up time."""
    row = conn.execute('SELECT j.kind,a.retry_reason FROM job_current j JOIN job_attempts a '
        'ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt '
        'WHERE j.workspace_id=%s AND j.project_id=%s AND j.id=%s',
        (scope.workspace, project, job_id)).fetchone()
    value = schedule(row['retry_reason']) if row and row['kind'] == 'land' else None
    if value and not conn.execute('SELECT %s::timestamptz<=clock_timestamp() AS due',
                                  (value['not_before'],)).fetchone()['due']:
        raise StorageError('storage.job_not_due')


def require_limits(conn, scope, project, job_id):
    """Recheck bounded continuation before each provider boundary."""
    row = conn.execute('SELECT current_attempt,accepted_at,clock_timestamp() AS now FROM job_current '
        'WHERE workspace_id=%s AND project_id=%s AND id=%s', (scope.workspace, project, job_id)).fetchone()
    if row is None:  # Atomic admission checks authority before accepting the Job.
        return
    if row['now'] >= row['accepted_at'] + timedelta(seconds=DEADLINE_SECONDS):
        raise StorageError('storage.landing_continuation_deadline')
    if row['current_attempt'] > MAX_ATTEMPTS:
        raise StorageError('storage.landing_continuation_budget_exhausted')


def _retryable(tx, request, result):
    from . import landing_jobs
    if (result.get('merged') is not False or result.get('no_effect') is not True
            or result.get('binding') != request['binding'] or not landing_jobs.no_effect(tx, request)):
        return False
    reason = result.get('reason')
    if reason in {'merge_busy', 'merge_in_progress', 'landing.reconciled_unissued'}:
        return True
    if reason not in {'delivery_attempt_recorded', 'delivery_attempt_already_recorded'}:
        return False
    # A gate that could not run is a temporary wait. A completed red gate is
    # never converted to an automatic retry, even though it issued no push.
    from .delivery_recovery_cards import preflight_abort
    fact = landing_jobs.attempts.latest(tx, request['binding']['mission_id'])
    if fact is None:
        return False
    body = fact['payload']
    return bool(preflight_abort(tx, body['mission_id'], tx.require(body['decision_id']),
                                tx.require(body['pr_id'])))


def blocker(tx, request, result):
    """Keep a useful, bounded gate diagnosis beside the stable machine reason."""
    if result.get('reason') not in {'delivery_attempt_recorded', 'delivery_attempt_already_recorded'}:
        return None
    from .delivery_gates import receipts
    from .landing_jobs import attempts, binding
    _, run, pr = binding(tx, request['binding']['run_id'])
    after = attempts.created_at(tx, request['action_event_id'])
    gates = [(attempts.created_at(tx, gate.id), gate) for gate in receipts(tx, run.id, pr)
             if gate.payload.get('disposition') != 'green' and attempts.created_at(tx, gate.id) > after]
    if not gates:
        return None
    _, gate = max(gates, key=lambda item: item[0])
    value = gate.payload
    return {'kind': 'composition_gate', 'reason': value.get('disposition'), 'receipt_id': gate.id,
            'failed_modules': [str(name)[:200] for name in (value.get('failed_modules') or [])[:16]],
            'wedged_modules': [str(name)[:200] for name in (value.get('wedged_modules') or [])[:16]],
            'exit_code': value.get('exit_code')}


def prepare(conn, scope, project, blobs, job, result):
    """Check exact admission and no-effect evidence before recording a wait."""
    if job['kind'] != 'land' or not isinstance(result, dict):
        return result, None
    from . import landing_jobs
    request = blobs.read_json(job['request_ref'])
    tx = GraphStore(conn, scope, project, project_only=True)
    landing_jobs.require_job(tx, conn, job, request)
    if result.get('merged') is True:
        if landing_jobs.completed(tx, request) != result:
            raise StorageError('storage.landing_completion_unproven')
        return result, None
    if not _retryable(tx, request, result):
        return result, None
    if request['actor'] != str(scope.principal):
        raise StorageError('storage.landing_principal_changed')
    now = conn.execute('SELECT clock_timestamp() AS now').fetchone()['now']
    deadline = job['accepted_at'] + timedelta(seconds=DEADLINE_SECONDS)
    stop = ('landing.continuation_deadline' if now >= deadline else
            'landing.continuation_budget_exhausted' if job['current_attempt'] >= MAX_ATTEMPTS else None)
    if stop:
        return {**result, 'continuation': {'state': 'blocked', 'reason': stop,
                'next_action': 'owner_decision', 'deadline': deadline.isoformat(),
                'attempt_limit': MAX_ATTEMPTS}}, None
    value = {'schema': SCHEMA, 'state': 'waiting', 'next_action': 'land',
        'reason': result['reason'], 'not_before': min(now + timedelta(seconds=WAIT_SECONDS), deadline).isoformat(),
        'deadline': deadline.isoformat(), 'attempt_limit': MAX_ATTEMPTS}
    return {**result, 'continuation': value}, value


def enqueue(conn, scope, project, job_id, value):
    """The preceding terminal attempt stays in history; the outcome stays open."""
    if value is None:
        return
    row = conn.execute('UPDATE jobs SET version=version+1,current_attempt=current_attempt+1,'
        'claim_token=NULL,lease_until=NULL,result_ref=NULL WHERE workspace_id=%s AND project_id=%s AND id=%s '
        'RETURNING current_attempt', (scope.workspace, project, job_id)).fetchone()
    conn.execute('INSERT INTO job_attempts(workspace_id,job_id,project_id,attempt,status,retry_reason,retry_kind) '
        "VALUES(%s,%s,%s,%s,'queued',%s,'auto')", (scope.workspace, job_id, project,
        row['current_attempt'], json.dumps(value, sort_keys=True)))
    record(conn, scope, project, job_id, 'job.continued', {'continuation': value})


def due(conn, scope, project, job_id):
    try:
        require_due(conn, scope, project, job_id)
        return True
    except StorageError as error:
        if str(error) != 'storage.job_not_due':
            raise
        return False


def recover(jobs):
    """Settle lost workers first; only proved unperformed work can continue."""
    graph = jobs.graph
    with graph.database.read_snapshot(graph.scope) as conn:
        rows = conn.execute(RECOVERY_QUERY,
            (graph.scope.workspace, graph.project, graph.scope.principal)).fetchall()
    from .landing_jobs import reconcile
    for row in rows:
        try:
            reconcile(jobs, row['id'], expected_version=row['version'], automatic=True)
        except StorageError as error:
            # A refused job stays unsettled for a person; the jobs after it still get their turn.
            if str(error) not in QUIET_REFUSALS and (row['id'], str(error)) not in _reported:
                _reported.add((row['id'], str(error)))
                LOG.warning('Landing job %s cannot be settled from recorded facts: %s', row['id'], error)
