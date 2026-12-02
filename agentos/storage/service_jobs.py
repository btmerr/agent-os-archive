"""Existing Jobs interface over native ledgers and leased planning workers."""

from functools import partial
import json
import secrets
import sys
import threading
import time

from agentos.oracle.jobs import Jobs, PERMANENTLY_INVALID_ERRORS
from agentos.planning_retry_transient import rolled_back
from agentos.transitions import FINAL_STATES
from .database import StorageError, FencedDatabase, require_project
from .job_details import JobDetails
from .job_history import record
from .job_service import KINDS, invoke, retry_allowed
from .job_views import JobViews
from .jobs import JobStore
from .planning_worker import DISPATCH_KINDS, PlanningWorker, guard_dispatch


def accepted_principal(conn, scope, project, job_id):
    """Only the immutable native acceptance publisher owns worker dispatch."""
    rows = conn.execute("SELECT principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND kind='job.accepted'", (scope.workspace, project, 'job:' + job_id)).fetchall()
    if len(rows) != 1:
        raise StorageError('storage.job_acceptance_identity_unproven')
    return rows[0]['principal_id']


def retry_attempt(conn, scope, project, job_id, *, expected_version, retry_kind, reason, retry_actor):
    """Accept and attribute a retry in one transaction and one history version."""
    prior = conn.execute('SELECT error_code FROM job_attempts WHERE workspace_id=%s AND job_id=%s '
        'AND attempt=(SELECT current_attempt FROM jobs WHERE workspace_id=%s AND id=%s)',
        (scope.workspace, job_id, scope.workspace, job_id)).fetchone()
    if prior and prior['error_code'] == 'worker_outcome_unknown':
        raise StorageError('storage.job_reconciliation_required')
    changed = conn.execute("UPDATE jobs SET current_attempt=current_attempt+1, version=version+1, "
        "result_ref=NULL, lease_until=NULL, claim_token=NULL WHERE workspace_id=%s AND project_id=%s "
        "AND id=%s AND version=%s AND EXISTS (SELECT 1 FROM job_current c WHERE c.workspace_id=jobs.workspace_id "
        "AND c.id=jobs.id AND c.status='error') RETURNING current_attempt",
        (scope.workspace, project, job_id, expected_version)).fetchone()
    if changed is None:
        raise StorageError('storage.job_retry_refused')
    conn.execute("INSERT INTO job_attempts (workspace_id,project_id,job_id,attempt,status,retry_kind,retry_reason) "
        "VALUES (%s,%s,%s,%s,'queued',%s,%s)",
        (scope.workspace, project, job_id, changed['current_attempt'], retry_kind, reason))
    # There is no retry_actor column: keep it in this attempt's immutable detail.
    record(conn, scope, project, job_id, 'job.retried', {'retry_actor': retry_actor})


# Materialize the queued jobs before probing acceptance evidence. OFFSET 0 keeps
# the journal lookup correlated. A journal scan timed out on the core and left
# waiting landing jobs unclaimed (2026-11-10).
QUEUED_QUERY = """WITH candidates AS MATERIALIZED (
 SELECT j.workspace_id,j.project_id,j.id,j.accepted_at FROM job_current j
 WHERE j.workspace_id=%s AND j.project_id=%s AND j.status='queued' AND j.kind=ANY(%s)
)
SELECT j.id FROM candidates j WHERE EXISTS (
 SELECT 1 FROM journal e WHERE e.workspace_id=j.workspace_id AND e.project_id=j.project_id
 AND e.stream='job:'||j.id AND e.kind='job.accepted' AND e.principal_id=%s OFFSET 0
) ORDER BY j.accepted_at,j.id LIMIT 100"""


# The job kinds the SQLite runner classified for a provider-capacity fact.
QUOTA_SIGNAL_KINDS = ('new_idea', 'planning', 'plan_queued_idea', 'reply', 'goal_acceptance')


class ServiceJobs:
    start = Jobs.start
    close = Jobs.close
    _record_planning_quota_signal = Jobs._record_planning_quota_signal

    def __init__(self, service):
        self.service, self.graph = service, service.graph
        self.blobs = service._native_reconcile.__self__.blobs
        if self.blobs is None:
            raise StorageError('storage.planning_blobs_required')
        self._launch_lock, self._workers, self._closed = threading.RLock(), set(), False
        self.store = JobStore(self.graph.database, self.blobs)
        root = service.state_root / 'planning-streams' / str(self.graph.project) / str(self.graph.scope.principal)
        self.worker = PlanningWorker(self.graph.database, self.blobs, self.graph.scope, self.graph.project,
            handlers={kind: partial(invoke, service, kind) for kind in KINDS}, stream_root=root,
            on_failure=self._record_quota_signal)
        self.views = JobViews(self.graph, self.blobs, stream_root=self.worker.stream_root)

    def bind(self, service):
        if service is not self.service or self._closed:
            raise StorageError('storage.planning_service_mismatch')
        return self

    def get(self, job_id, *, after_attempt=0, after_recovery=0):
        return self.views.read(job_id, after_attempt=after_attempt, after_recovery=after_recovery)

    def snapshot(self):
        return self.views.read()

    def reconcile_job(self, job_id, *, expected_version):
        job = self.get(job_id)
        if job is not None and job['kind'] == 'browser_act':
            from .browser_jobs import reconcile
            return reconcile(self, job_id, expected_version=expected_version)
        if job is not None and job['kind'] == 'land':
            from .landing_jobs import reconcile
            return reconcile(self, job_id, expected_version=expected_version)
        from .planning_reconciliation import reconcile
        return reconcile(self, job_id, expected_version=expected_version)

    def submit(self, *, kind, request, meta=None, stream_dir=None, launch=True):
        if kind == 'browser_act':
            raise StorageError('storage.browser_admission_required')
        if kind == 'land':
            raise StorageError('storage.landing_admission_required')
        if kind not in KINDS or not isinstance(request, dict):
            raise StorageError('storage.planning_handler_unavailable')
        with self._launch_lock:
            if self._closed:
                raise RuntimeError('Jobs registry is closed')
            job_id = secrets.token_hex(12)
            request = {**request, 'actor': request.get('actor', 'operator-brain')
                       if kind == 'goal_acceptance' else str(self.graph.scope.principal)}
            with self.graph.transaction() as tx:
                found = False
                if kind == 'goal_acceptance':
                    from .acceptance_jobs import existing
                    found, prior_id = existing(self.service, request)
                    if found:
                        job_id = prior_id
                if kind == 'plan_queued_idea':
                    from .idea_planning_claims import eligible
                    eligible(tx, request.get('idea_id'), expected_digest=request.get('expected_revision_digest'))
                    from .planning_failures import retry_existing
                    prior_id = retry_existing(self, tx, request, meta or {})
                    if prior_id is not None:
                        found, job_id = True, prior_id
                from .effect_guard import check
                check('job.accept:' + kind, request, job_id)
                if not found:
                    self.store.accept_locked(tx.conn, tx.scope, tx.project, job_id=job_id, kind=kind, request=request,
                        meta={**(meta or {}), 'actor': str(self.graph.scope.principal)})
            if launch and job_id is not None:
                self.launch(job_id)
            return job_id

    def launch(self, job_id):
        with self._launch_lock:
            if self._closed:
                return
            job = self.store.get(self.graph.scope, self.graph.project, job_id)
            if job is None or job['status'] != 'queued':
                return
            from agentos.core_release import release_draining
            if release_draining(getattr(self.service, 'state_root', None)):
                return  # stays queued; the next tick claims it after the release
            if job['kind'] not in KINDS:
                raise StorageError('storage.planning_handler_unavailable')
            with self.graph.database.read_snapshot(self.graph.scope) as conn:
                if accepted_principal(conn, self.graph.scope, self.graph.project, job_id) != self.graph.scope.principal:
                    return
            try:
                with self.graph.database.transaction(self.graph.scope) as conn:
                    claimed = self.store.claim_locked(conn, self.graph.scope, self.graph.project,
                        job_id=job_id, expected_version=job['version'])
                    if job['kind'] in DISPATCH_KINDS:
                        # Restart recovery reads this guard and the worker's dispatch fact.
                        claimed = guard_dispatch(conn, self.graph.scope, self.graph.project, job_id, claimed)
            except StorageError as exc:
                if str(exc) in {'storage.job_claim_refused', 'storage.job_not_due'}:
                    return
                raise
            thread = threading.Thread(target=self._run, args=(job_id, claimed), name=f'native-planning-{job_id[:8]}', daemon=True)
            self._workers.add(thread)
            try:
                thread.start()
            except BaseException:
                self._workers.discard(thread)
                self.store.finish(self.graph.scope, self.graph.project, job_id, claimed['token'],
                    error_code='worker_outcome_unknown', error_detail={'code': 'planning.worker_start_failed'})
                raise

    def _run(self, job_id, claimed):
        try:
            self.worker.run_claimed(job_id, claimed)
        except Exception:
            # The leased worker retains its failure and transcript; no implicit retry.
            pass
        finally:
            with self._launch_lock:
                self._workers.discard(threading.current_thread())

    def _record_quota_signal(self, job, claimed, exc):
        """Record a failed planning turn's provider-capacity fact before its outcome, as the SQLite runner does.

        Without it a native usage-limit failure ended as worker_outcome_unknown
        and recorded no quota observation (reported 2026-11-19)."""
        if job['kind'] in QUOTA_SIGNAL_KINDS and getattr(exc, 'code', None) != 'oracle.quota_exhausted':
            # A typed quota refusal was already recorded by the service.
            self._record_planning_quota_signal(claimed['request'], json.dumps(job['meta'] or {}), str(exc))

    #: Seconds between passes that settle Ideas left claimed in planning.
    STRANDED_PASS_SECONDS = 3600
    _stranded_at = None

    def reconcile(self):
        self.store.expire(self.graph.scope, self.graph.project, limit=1000)
        # A planning attempt fenced before its handler ran is settled and
        # queued once; every other fenced attempt keeps manual recovery.
        from .planning_reconciliation import recover_restart_fenced
        recover_restart_fenced(self)
        self._settle_stranded()
        from .landing_continuation import recover, due
        recover(self)
        with self.graph.database.transaction(self.graph.scope) as conn:
            require_project(conn, self.graph.scope, self.graph.project)
            queued = conn.execute(QUEUED_QUERY,
                (self.graph.scope.workspace, self.graph.project, list(KINDS), self.graph.scope.principal)).fetchall()
        for row in queued:
            with self.graph.database.read_snapshot(self.graph.scope) as conn:
                ready = due(conn, self.graph.scope, self.graph.project, row['id'])
            if ready:
                self.launch(row['id'])

    def _settle_stranded(self):
        """Hourly: settle Ideas a finished planning job left claimed (26 on 2026-11-09).

        The pass walks every Idea in planning, so it runs on its own thread.
        Inline it held the worker's tick for 631 s (2026-11-10).
        """
        now = time.monotonic()
        with self._launch_lock:
            if self._closed or (self._stranded_at is not None
                                and now - self._stranded_at < self.STRANDED_PASS_SECONDS):
                return
            if any(thread.name == 'planning-settlement' for thread in self._workers):
                return
            self._stranded_at = now
            thread = threading.Thread(target=self._settle_pass, name='planning-settlement', daemon=True)
            self._workers.add(thread)
            thread.start()

    def _settle_pass(self):
        try:
            self._settle()
        finally:
            with self._launch_lock:
                # The hour counts from the end of a pass, so a reconcile that
                # found this pass running cannot start another as it ends.
                self._stranded_at = time.monotonic()
                self._workers.discard(threading.current_thread())

    def _settle(self):
        from .queued_planning import settle_stranded
        from agentos.idea_settlement import recover_stranded_close_outs
        try:
            # First record what merged Builds delivered, so the pass below
            # judges each Idea by its true open requirements.
            recovered = recover_stranded_close_outs(self.service)
            if recovered:
                print(f'planning settlement pass closed out {len(recovered)} merged Idea(s): '
                      f'{[item["idea"] for item in recovered]}', file=sys.stderr, flush=True)
        except Exception as exc:
            print(f'merged close-out recovery failed: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
        try:
            settled = settle_stranded(self.graph, self.blobs)
        except Exception as exc:
            print(f'planning settlement pass failed: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
            return
        if settled:
            print(f'planning settlement pass settled {len(settled)} Idea(s): {settled}', file=sys.stderr, flush=True)

    def retry(self, job_id, *, launch=True, expected_version=None, retry_kind='owner', reason='owner retry'):
        if retry_kind not in {'owner', 'auto'} or not isinstance(reason, str) or not reason.strip():
            raise ValueError('storage.invalid_job_retry_attribution')
        job = self.store.get(self.graph.scope, self.graph.project, job_id)
        if job is None:
            return None
        if expected_version is not None and (type(expected_version) is not int or job['version'] != expected_version):
            raise StorageError('storage.job_retry_version_conflict')
        if job['status'] != 'error':
            return self.get(job_id)
        graph = self.graph
        guarded = FencedDatabase(graph.database, graph.scope, graph.project, identity=('planning-retry', job_id),
            validate=lambda conn: retry_allowed(conn, graph, job_id), scope_error='storage.planning_retry_scope_mismatch')
        with guarded.transaction(graph.scope) as conn:
            retry_attempt(conn, graph.scope, graph.project, job_id, expected_version=job['version'],
                retry_kind=retry_kind, reason=reason, retry_actor=str(graph.scope.principal))
        if launch:
            self.launch(job_id)
        return self.get(job_id)

    def dismiss(self, job_id):
        job = self.get(job_id)
        if job is None:
            return 'not_found', None
        reason = dismiss_reason(self.graph, job)
        if reason is None:
            return 'ineligible', job
        JobDetails(self.graph.database, self.blobs).dismiss(self.graph.scope, self.graph.project, job_id,
            expected_version=job['version'], key=f"dismiss:{job_id}:{job['version']}",
            obsolete=reason != 'permanently_invalid')
        return 'dismissed', self.get(job_id)


def _proposed_missions(graph, revision):
    """Missions proposed by this Conversation revision or any revision it supersedes."""
    missions, seen, frontier = set(), set(), [revision]
    while frontier and len(seen) < 64:
        current = frontier.pop()
        if current in seen:
            continue
        seen.add(current)
        missions.update(node.id for _, node in graph.neighbors(current, edge_type='proposes')
                        if node.type == 'Mission')
        frontier.extend(node.id for _, node in graph.neighbors(current, edge_type='supersedes'))
    return sorted(missions)


def dismiss_reason(graph, job):
    """Why an owner may dismiss this failed job, or None while it could still run.

    A job is dismissible when its request is permanently invalid, when
    reconciliation rolled its publication back, when its Conversation revision
    was superseded, or when every Mission that Conversation proposed is final.
    """
    if not job or job.get('status') != 'error':
        return None
    if (job.get('error') or {}).get('code') in PERMANENTLY_INVALID_ERRORS:
        return 'permanently_invalid'
    if rolled_back(job):
        return 'publication_rolled_back'
    association = job.get('association') or {}
    if association.get('type') != 'conversation' or not association.get('id'):
        return None
    revision = str(association['id'])
    if graph.neighbors(revision, edge_type='supersedes', direction='in'):
        return 'conversation_superseded'
    missions = _proposed_missions(graph, revision)
    if not missions:
        return None
    rows = []
    for offset in range(0, len(missions), 1000):
        rows.extend(graph.mission_rows(mission_ids=missions[offset:offset + 1000], limit=1000))
    if all(str(row.get('state') or '') in FINAL_STATES for row in rows):
        return 'proposals_final'
    return None
