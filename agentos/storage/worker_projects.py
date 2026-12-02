"""One resident worker process for an explicit set of authorized local projects."""

from contextlib import ExitStack
from datetime import datetime
from functools import partial
import threading
import time
from uuid import UUID

from .database import StorageError
from .project_graph import ProjectGraph


def selected(service):
    graph = getattr(service, 'graph', None)
    if not isinstance(graph, ProjectGraph):
        return None
    raw = getattr(graph, 'runtime_config', {}).get('worker_projects')
    if raw is None:
        return None
    try:
        projects = [value if isinstance(value, UUID) else UUID(value) for value in raw]
    except (TypeError, ValueError, AttributeError):
        raise StorageError('storage.worker_projects_invalid') from None
    if (not isinstance(raw, list) or not 1 <= len(projects) <= 64
            or len(set(projects)) != len(projects) or graph.project not in projects):
        raise StorageError('storage.worker_projects_invalid')
    return projects


def validate(service, projects, *, attempts=3):
    """Fail closed on lost access; wait out a busy commit-order lock.

    Access is re-checked on every heartbeat. A lock wait beyond the statement
    budget is contention, not revocation: retrying keeps one busy write from
    stopping the whole worker plane (LockNotAvailable on journal_heads
    ended it twelve times before 2026-09-13).
    """
    import psycopg
    for attempt in range(1, attempts + 1):
        try:
            with service.graph.database.transaction(service.graph.scope) as conn:
                for project in projects:
                    conn.execute('SELECT agentos.require_access(%s,true)', (project,))
            return
        except psycopg.errors.LockNotAvailable:
            if attempt == attempts:
                raise
            time.sleep(attempt)


# The pending pipeline_recovery Decision contract of pipeline_choices: an
# asserted decides edge to the Mission and no asserted Answer yet. Both edge
# probes use graph_edges_dst, so evidence stays bounded per mission.
RECOVERY_PENDING = (
    "EXISTS(SELECT 1 FROM graph_edges d JOIN graph_nodes n ON n.workspace_id=d.workspace_id "
    "AND n.project_id=d.project_id AND n.id=d.src WHERE d.workspace_id=m.workspace_id "
    "AND d.project_id=m.project_id AND d.dst=m.id AND d.type='decides' AND d.kind='asserted' "
    "AND n.type='Decision' AND convert_from(n.payload,'UTF8')::jsonb->>'kind'='pipeline_recovery' "
    "AND NOT EXISTS(SELECT 1 FROM graph_edges a WHERE a.workspace_id=n.workspace_id "
    "AND a.project_id=n.project_id AND a.dst=n.id AND a.type='answers' AND a.kind='asserted'))")
# When the current verification began (the latest workflow.transition Event
# into VERIFYING; graph_edges_src bounds the probe per mission) and the
# mission's own time budget, limits.timeout_seconds.
_PAYLOAD = "convert_from(n.payload,'UTF8')::jsonb"


def entered_since(state_sql):
    """SQL for when mission ``m`` last entered the state ``state_sql`` names."""
    return ("(SELECT max(" + _PAYLOAD + "->>'at') FROM graph_edges p JOIN graph_nodes n "
            "ON n.workspace_id=p.workspace_id AND n.project_id=p.project_id AND n.id=p.dst "
            "WHERE p.workspace_id=m.workspace_id AND p.project_id=m.project_id AND p.src=m.id "
            "AND p.type='produced' AND p.kind='asserted' AND n.type='Event' "
            "AND " + _PAYLOAD + "->>'kind'='workflow.transition' AND " + _PAYLOAD + "->>'state'=" + state_sql + ")")


VERIFYING_SINCE = entered_since("'VERIFYING'")
TIME_BUDGET = (
    "(SELECT " + _PAYLOAD + "#>>'{limits,timeout_seconds}' FROM graph_nodes n "
    "WHERE n.workspace_id=m.workspace_id AND n.project_id=m.project_id AND n.id=m.id AND n.type='Mission')")
# The service's own budget when a mission names no limits.timeout_seconds.
DEFAULT_TIME_BUDGET_SECONDS = 3600.0


def overrun_seconds(row, now):
    """Seconds the current verification has run, once past the mission budget.

    Observation only: elapsed time never fails verification and nothing is
    killed. An overrun pipeline only stops holding deploy activation.
    """
    since, budget = row.get('verifying_since'), row.get('timeout_seconds')
    if not since:
        return None
    try:
        started = datetime.fromisoformat(str(since).replace('Z', '+00:00')).timestamp()
        limit = float(DEFAULT_TIME_BUDGET_SECONDS if budget is None else budget)
    except (TypeError, ValueError):
        return None
    elapsed = float(now) - started
    return elapsed if elapsed > limit else None


def parked(row):
    """Restart parked this pipeline for its owner; no stage is running.

    Either recovery fact suffices: the owner's pending choice, or the exact
    advisory the restart recorded. Answering the choice clears both.
    """
    from .pipeline_choices import REQUESTED
    return row.get('recovery_pending') is True or row.get('blocked_reason') == REQUESTED


def pipeline_evidence(conn, workspace, project=None):
    """Every VERIFYING/REVIEWING mission with its current recovery evidence."""
    where, params = 'm.workspace_id=%s', [workspace]
    if project is not None:
        where, params = where + ' AND m.project_id=%s', [workspace, project]
    return conn.execute(
        'SELECT m.id AS mission_id,m.project_id,m.blocked_reason,' + RECOVERY_PENDING + ' AS recovery_pending,'
        + VERIFYING_SINCE + ' AS verifying_since,' + TIME_BUDGET + ' AS timeout_seconds '
        "FROM missions m WHERE " + where + " AND m.state IN ('VERIFYING','REVIEWING') ORDER BY m.id",
        params).fetchall()


def legacy_pipeline_evidence(conn):
    """pipeline_evidence as one read of a read-only SQLite graph snapshot."""
    rows = conn.execute(
        "SELECT m.mission_id,m.blocked_reason,EXISTS(SELECT 1 FROM edges d JOIN nodes n ON n.id=d.src "
        "WHERE d.dst=m.mission_id AND d.type='decides' AND d.kind='asserted' AND n.type='Decision' "
        "AND json_extract(n.payload,'$.kind')='pipeline_recovery' AND NOT EXISTS(SELECT 1 FROM edges a "
        "JOIN nodes s ON s.id=a.src WHERE a.dst=n.id AND a.type='answers' AND a.kind='asserted')),"
        "(SELECT max(json_extract(n.payload,'$.at')) FROM edges p JOIN nodes n ON n.id=p.dst "
        "WHERE p.src=m.mission_id AND p.type='produced' AND p.kind='asserted' AND n.type='Event' "
        "AND json_extract(n.payload,'$.kind')='workflow.transition' "
        "AND json_extract(n.payload,'$.state')='VERIFYING'),"
        "(SELECT json_extract(n.payload,'$.limits.timeout_seconds') FROM nodes n "
        "WHERE n.id=m.mission_id AND n.type='Mission') "
        "FROM missions m WHERE m.state IN ('VERIFYING','REVIEWING') ORDER BY m.mission_id").fetchall()
    return [{'mission_id': str(identity), 'blocked_reason': reason, 'recovery_pending': bool(pending),
             'verifying_since': since, 'timeout_seconds': budget}
            for identity, reason, pending, since, budget in rows]


def _current_rows(service, states):
    """Use the scoped projection read instead of hydrating Build details."""
    from agentos.service import MissionService
    from .mission_rows import PostgresMissionRows
    if isinstance(service, MissionService):
        graph = service.graph
        return PostgresMissionRows(graph.database, graph.scope, graph.project).all_current(states=states)
    return service.list_missions(states=states)


def active_build_count(service):
    return len(_current_rows(service, ('APPROVED', 'RUNNING', 'VERIFYING', 'REVIEWING', 'DRAFT_READY')))


def pipeline_rows(service):
    """Heartbeat needs current live IDs, not recovery cards or mission detail."""
    from agentos.service import MissionService
    states = ('VERIFYING', 'REVIEWING')
    if isinstance(service, MissionService):
        graph = service.graph
        with graph.database.read_snapshot(graph.scope) as conn:
            rows = _current_rows(service, states)
            held = {row['mission_id'] for row in pipeline_evidence(conn, graph.scope.workspace, graph.project)
                    if parked(row)}
        return [row for row in rows if row['mission_id'] not in held and not parked(row)]
    return [row for row in _current_rows(service, states) if not parked(row)]


class HostCanaries:
    """Share actual host observations, without issuing a canary per repository."""

    def __init__(self, base, services):
        self.base, self.services = base, services
        self.lock, self.ready = threading.RLock(), False
        self.started = False
        self.copied = {}
        self.refresh = base.maybe_schedule_canary_refresh

    def sync(self):
        from agentos.engine_health import cached_canary_table, cached_quota_table, set_cached_canary, record_quota_event
        quotas = cached_quota_table(self.base.graph)
        for engine, observation in cached_canary_table(self.base.graph).items():
            source = self.base.graph.get(observation.get('event_id'))
            if source is None:
                continue
            for service in self.services:
                key = (service.graph.project, engine)
                if service is self.base or self.copied.get(key) == source.id:
                    continue
                cached_quota_table(service.graph)
                with service.graph.transaction() as tx:
                    node = tx.put_node('Event', {**source.payload, 'shared_host_source_event': source.id}, {'creator': 'agentos'})
                    # Quota keeps its original observation time; it cannot
                    # overrule a newer failure observed in this project.
                    quota = quotas.get(engine)
                    if quota and quota.get('observed_at') == observation.get('observed_at'):
                        record_quota_event(service.graph, quota)
                set_cached_canary(service.graph, engine, {**observation, 'event_id': node.id})
                self.copied[key] = source.id

    def startup(self, service):
        with self.lock:
            if not self.started:
                self.base.run_startup_canaries()
                self.ready, self.started = bool(self.base.startup_canaries_ready), True
            try:
                self.sync()
            except Exception as exc:
                from .database import commit_order_busy
                if commit_order_busy(exc):
                    # Provider work is complete. Only its idempotent sharing
                    # across projects may be retried without another canary.
                    exc.agentos_canary_sync_busy = True
                raise
            service.startup_canaries_ready = self.ready

    def tick(self, **kwargs):
        with self.lock:
            result = self.refresh(**kwargs)
            self.sync()
            return result


def in_pipeline(states):
    """Every project's live VERIFYING/REVIEWING missions, as one sorted list."""
    return sorted({identity for value in states.values() for identity in value.get('verifying_reviewing', [])})


def driver_health(states):
    """A healthy project cannot hide another project's stalled Driver."""
    ticks = [value.get('driver_last_tick_at') for value in states.values()]
    if any(tick is None for tick in ticks):
        return {'driver_last_tick_at': None, 'active_build_count': None}
    return {'driver_last_tick_at': min(ticks),
            'active_build_count': sum(value['active_build_count'] for value in states.values())}


def run_projects(service, worker, **options):
    projects = selected(service)
    if projects is None:
        return worker(service, **options)
    from agentos.worker import read_heartbeat, write_heartbeat
    from .http_service import compose
    from .service_launch import close_bound_service

    stop = options.get('stop_event') or threading.Event()
    started, lock = time.time(), threading.RLock()
    previous = read_heartbeat(service.state_root)
    write_heartbeat(service.state_root, worker_started_at=started, canaries_ready=False, startup_complete=False,
        projects=list(map(str, projects)))
    validate(service, projects)
    states = {project: {'canaries_ready': False, 'startup_complete': False, 'verifying_reviewing': []} for project in projects}
    errors, threads, services = [], [], []
    def publish(project, **state):
        with lock:
            validate(service, projects)
            states[project] = state
            return write_heartbeat(service.state_root, worker_started_at=started,
                canaries_ready=all(value.get('canaries_ready', False) for value in states.values()),
                startup_complete=all(value.get('startup_complete') is True for value in states.values()),
                startup={'projects': {str(key): value.get('startup') for key, value in states.items()}},
                pipeline_recovery={'projects': {str(key): value.get('pipeline_recovery') for key, value in states.items()}},
                follow_through={'projects': {str(key): value.get('follow_through') for key, value in states.items()}},
                verifying_reviewing=in_pipeline(states),
                **driver_health(states),
                projects=list(map(str, projects)))
    def drive(bound, canaries):
        try:
            worker(bound, **(options | {'stop_event': stop}), heartbeat=partial(publish, bound.graph.project),
                canaries=canaries, incarnation=(started, previous))
        except BaseException as exc:
            errors.append(exc)
            stop.set()
    with ExitStack() as cleanup:
        for project in projects:
            if project == service.graph.project:
                bound = service
            else:
                bound, jobs = compose(service, service.graph.scope, project)
                cleanup.callback(bound.graph.close)
                cleanup.callback(close_bound_service, bound)
                cleanup.callback(jobs.close)
            services.append(bound)
        canaries = HostCanaries(service, services)
        for bound in services:
            original = bound.maybe_schedule_canary_refresh
            bound.maybe_schedule_canary_refresh = canaries.tick
            cleanup.callback(setattr, bound, 'maybe_schedule_canary_refresh', original)
            thread = threading.Thread(target=drive, args=(bound, canaries.startup), name=f'project-worker-{bound.graph.project}')
            threads.append(thread)
        try:
            for thread in threads:
                thread.start()
            while not stop.wait(0.2):
                if any(not thread.is_alive() for thread in threads):
                    stop.set()
        finally:
            stop.set()
            for thread in threads:
                if thread.ident is not None:
                    thread.join()
            # Keep the pipelines this worker stopped: the next worker resumes
            # one automatically only if this heartbeat lists it.
            write_heartbeat(service.state_root, worker_started_at=started, canaries_ready=False, startup_complete=False,
                verifying_reviewing=in_pipeline(states), projects=list(map(str, projects)))
        if errors:
            raise errors[0]
