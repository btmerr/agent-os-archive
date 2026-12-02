"""Caller preconditions checked inside an effect's own write transaction.

A caller that prepares an effect outside a transaction (the Operator
Brain's progress pass) installs a guard for the current thread. The write
paths that accept the effect call ``check`` inside their transaction, after
their own eligibility checks and before the write. The guard rechecks the
caller's authority and target there and raises ``EffectRefused`` to stop
the effect; any record it writes commits or rolls back with the effect.
With no guard installed, ``check`` does nothing.

The module also holds the two narrow current-state reads such a guard
needs. Their status and scope predicates run in SQL before any limit, so
their cost follows the goal's scope, not the repository's history.
"""

from contextlib import contextmanager
from contextvars import ContextVar
import threading

from .database import StorageError, require_project

_GUARD = ContextVar("agentos_effect_guard", default=None)


class EffectRefused(StorageError):
    """The installed guard refused the effect; nothing was written."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__("storage.effect_refused:" + reason)


@contextmanager
def guarded(check_effect):
    """Install ``check_effect(effect, request, effect_id)`` for this thread."""
    token = _GUARD.set((threading.get_ident(), check_effect))
    try:
        yield
    finally:
        _GUARD.reset(token)


def check(effect: str, request, effect_id=None) -> None:
    """Run the guard installed by this thread, if any."""
    installed = _GUARD.get()
    if installed is None or installed[0] != threading.get_ident():
        return
    installed[1](effect, request, effect_id)


#: Live attempts in the project. The status index drives it, so the rows it
#: visits follow live work, not job history.
LIVE_JOBS_SQL = (
    "SELECT a.job_id, j.association_id FROM job_attempts a JOIN jobs j "
    "ON j.workspace_id=a.workspace_id AND j.id=a.job_id AND j.current_attempt=a.attempt "
    "WHERE a.workspace_id=%s AND a.project_id=%s AND a.status=ANY(%s::text[])")
#: Scoped live jobs, plus tracked jobs that have since finished ``done``.
OCCUPANCY_JOBS_SQL = (
    "SELECT j.id, j.association_id, a.status FROM job_attempts a JOIN jobs j "
    "ON j.workspace_id=a.workspace_id AND j.id=a.job_id AND j.current_attempt=a.attempt "
    "WHERE a.workspace_id=%s AND a.project_id=%s AND a.status=ANY(%s::text[]) AND j.association_id=ANY(%s::text[]) "
    "UNION SELECT j.id, j.association_id, a.status FROM jobs j JOIN job_attempts a "
    "ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt "
    "WHERE j.workspace_id=%s AND j.project_id=%s AND j.id=ANY(%s::text[]) "
    "AND j.association_id=ANY(%s::text[]) AND a.status='done'")
MISSIONS_IN_FLIGHT_SQL = (
    "SELECT count(*) AS n FROM missions WHERE workspace_id=%s AND project_id=%s "
    "AND id=ANY(%s::text[]) AND state=ANY(%s::text[])")
#: A live job for one exact association, accepted since a time. It is driven
#: by the status index, so finished history for the association is not read.
ACCEPTED_JOB_SQL = (
    "SELECT j.id FROM job_attempts a JOIN jobs j "
    "ON j.workspace_id=a.workspace_id AND j.id=a.job_id AND j.current_attempt=a.attempt "
    "WHERE a.workspace_id=%s AND a.project_id=%s AND a.status=ANY(%s::text[]) "
    "AND j.association_type=%s AND j.association_id=%s AND j.kind=%s AND j.accepted_at>=%s "
    "ORDER BY j.accepted_at,j.id LIMIT 1")


#: Any planning job that finished or was reconciled after a journal
#: position. The journal's position index bounds it by recent activity, and
#: the OFFSET 0 fence looks each journal row's job up by key: as a plain join
#: the planner could hash every job first (398 of 800 jobs read for no new
#: journal row under cheaper access policies, 2026-11-27).
JOBS_FINISHED_AFTER_SQL = (
    "SELECT 1 FROM journal l CROSS JOIN LATERAL (SELECT 1 FROM jobs j "
    "WHERE j.workspace_id=l.workspace_id AND j.id=substr(l.stream,5) "
    "AND j.kind=ANY(%s::text[]) OFFSET 0) j WHERE l.workspace_id=%s AND l.project_id=%s "
    "AND l.position>%s AND l.kind=ANY(%s::text[]) AND l.stream LIKE 'job:%%' LIMIT 1")
#: Scoped planning jobs whose worker outcome is unknown, with no display
#: limit or retention: the scope and error predicates come before the limit.
UNKNOWN_OUTCOME_JOBS_SQL = (
    "SELECT j.id, j.kind, j.version, j.association_id FROM jobs j JOIN job_attempts a "
    "ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt "
    "WHERE j.workspace_id=%s AND j.project_id=%s AND j.association_id=ANY(%s::text[]) "
    "AND j.kind=ANY(%s::text[]) AND a.status='error' AND a.error_code=%s "
    "ORDER BY j.accepted_at,j.id LIMIT %s")


def live_jobs(graph, *, job_statuses):
    """``({job id: association id}, journal position)`` for the project.

    The position is read first in the same snapshot: any job that finishes
    after this read is recorded at a later position.
    """
    scope, project = graph.scope, graph.project
    with graph.database.read_snapshot(scope) as conn:
        require_project(conn, scope, project)
        position = conn.execute("SELECT position FROM journal_heads WHERE workspace_id=%s",
                                (scope.workspace,)).fetchone()["position"]
        rows = conn.execute(LIVE_JOBS_SQL, (scope.workspace, project,
                                            sorted(job_statuses))).fetchall()
    return {row["job_id"]: row["association_id"] for row in rows}, int(position)


def jobs_finished_after(graph, *, position, job_kinds) -> bool:
    """Whether any job of ``job_kinds`` finished or was reconciled after ``position``."""
    scope, project = graph.scope, graph.project
    with graph.database.read_snapshot(scope) as conn:
        require_project(conn, scope, project)
        row = conn.execute(JOBS_FINISHED_AFTER_SQL, (
            sorted(job_kinds), scope.workspace, project, position,
            ["job.finished", "job.reconciled"])).fetchone()
    return row is not None


def unknown_outcome_jobs(graph, *, association_ids, job_kinds, error_code, limit=50):
    """Scoped jobs whose current attempt ended with ``error_code``, oldest first."""
    scope, project = graph.scope, graph.project
    with graph.database.read_snapshot(scope) as conn:
        require_project(conn, scope, project)
        rows = conn.execute(UNKNOWN_OUTCOME_JOBS_SQL, (
            scope.workspace, project, sorted(association_ids), sorted(job_kinds),
            error_code, limit)).fetchall()
    return [dict(row) for row in rows]


def goal_occupancy(graph, *, mission_ids, association_ids, mission_states,
                   job_statuses, tracked_job_ids=()):
    """Work holding a goal's slots, from authoritative current state.

    Returns ``(count, live_association_ids)``. ``count`` is the scoped
    Missions in ``mission_states``, plus the scoped jobs whose current attempt
    is in ``job_statuses``, plus the ``tracked_job_ids`` (jobs that were live
    before the caller collected its scope) that finished ``done``: their
    Mission may have been published after the scope was read.
    """
    scope, project = graph.scope, graph.project
    associations = sorted(association_ids)
    with graph.database.read_snapshot(scope) as conn:
        require_project(conn, scope, project)
        missions = conn.execute(MISSIONS_IN_FLIGHT_SQL, (
            scope.workspace, project, sorted(mission_ids),
            sorted(mission_states))).fetchone()["n"]
        rows = conn.execute(OCCUPANCY_JOBS_SQL, (
            scope.workspace, project, sorted(job_statuses), associations,
            scope.workspace, project, sorted(tracked_job_ids), associations)).fetchall()
    live = {row["association_id"] for row in rows if row["status"] in job_statuses}
    return int(missions) + len(rows), live


def accepted_job(graph, *, kind, association_type, association_id, since, job_statuses):
    """A live job of ``kind`` for one association accepted at or after ``since``.

    Only live jobs are read. A finished job either moved its target (a new
    Idea or conversation head, which the caller's target check refuses) or
    produced no effect, so it cannot make a second effect a duplicate.
    """
    scope, project = graph.scope, graph.project
    with graph.database.read_snapshot(scope) as conn:
        require_project(conn, scope, project)
        row = conn.execute(ACCEPTED_JOB_SQL, (scope.workspace, project, sorted(job_statuses),
                                              association_type, association_id, kind,
                                              since)).fetchone()
    return row["id"] if row else None
