"""Compute the legacy analytical report from a scoped native read snapshot.

The native computation exports the project into a disposable SQLite file and
takes tens of seconds on the retained dataset. HTTP reads therefore serve the
last completed report with its age. In the runtime planes the reports plane
computes it (report_walks); without that, a background thread refreshes it.
"""

from contextlib import closing
from contextvars import Context
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Thread
import time

from agentos.graph import Graph
from .report_snapshot import export_snapshot
from .query_documents import read_scope
from .database import StorageError, budgeted, require_project
from .read_budget import in_request

# A served report older than this starts one background refresh.
REFRESH_SECONDS = 300
# After a failed refresh, wait this long before trying again.
RETRY_SECONDS = 60

# The immutable report copy needs Conversation facts, not its repository dossier.
# Mission payloads stay complete because their approval digests are recomputed.
_REPORT_NODES_VIEW_SQL = (
    "CREATE TEMP VIEW nodes AS SELECT rowid AS rowid,id,type,schema_version,"
    "CASE WHEN type='Conversation' THEN json_remove(payload,'$.planning_impact') "
    "ELSE payload END AS payload,provenance,digest,chain_hash,envelope_commitment,"
    "envelope_chain_hash,created_at FROM main.nodes")


def planning_failures(graph):
    """Infrastructure-failed planning engines for a report snapshot.

    compute_native records the native rows on its snapshot. A snapshot that
    report_graph exports holds only settled planning jobs and no failed
    attempts, so it reports none.
    """
    return list(getattr(graph, '_native_planning_failures', None) or ())


def read(graph):
    if not in_request() or graph.database.transaction_active:
        return compute_native(graph)
    report, observation = graph.database.scoreboard_observations.observe(graph)
    if report is None:
        error = StorageError('storage.scoreboard_pending')
        error.observation = observation
        raise error
    return {**report, 'observation': observation}


def background_refresh_enabled():
    """Policy ``scoreboard.background_refresh``: off keeps the serve process from walking every mission bundle."""
    from agentos import policy
    try:
        return policy.get_bool('scoreboard.background_refresh')
    except Exception:
        return True


def schedule(graph):
    """Warm the first report outside HTTP; later refreshes follow reads."""
    try:
        graph.database.scoreboard_observations.warm(graph)
    except Exception:
        # Diagnostics availability must not stop worker supervision.
        pass


class ScoreboardObservations:
    def __init__(self):
        self.lock = Lock()
        self.entries = {}
        self.closed = False
        self.thread = None
        # Set by report_walks.install: the reports plane walks, this process reads.
        self.source = None

    def observe(self, graph):
        # The report covers project data only. Every cached read repeats the
        # caller's own project check, including after a revocation.
        with graph.database.transaction(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
        if self.source is not None:
            return self._observe_file(graph)
        with self.lock:
            entry = self._entry(graph)
            report = entry.get('report')
            age = time.monotonic() - entry['published'] if report is not None else None
            if report is None or age >= REFRESH_SECONDS:
                self._start(graph, entry)
            observation = dict(state='ready' if report is not None else 'failed' if entry.get('error')
                               else 'warming' if background_refresh_enabled() else 'disabled',
                               refreshing=self.thread is not None and self.thread.is_alive(),
                               error=entry.get('error'))
            if report is None:
                return None, observation
            return deepcopy(report), dict(observation, observed_at=entry['observed_at'], age_seconds=round(age, 3),
                                          stale=age >= REFRESH_SECONDS)

    def _observe_file(self, graph):
        """The plane's last good report and its age; never starts a walk."""
        from .report_walks import observation, walk_key
        document, status = self.source.read('scoreboard', walk_key('scoreboard', graph))
        observed = observation(document, status, cadence=REFRESH_SECONDS)
        if document is None:
            if observed['state'] == 'warming' and not background_refresh_enabled():
                observed['state'] = 'disabled'
            return None, observed
        return deepcopy(document['report']), observed

    def warm(self, graph):
        if self.source is not None:
            return
        with self.lock:
            entry = self._entry(graph)
            if entry.get('report') is None:
                self._start(graph, entry)

    def _entry(self, graph):
        key = (graph.scope.workspace, graph.project)
        entry = self.entries.get(key)
        if entry is None:
            if len(self.entries) >= 8:
                self.entries.pop(next(iter(self.entries)))
            entry = self.entries[key] = {'retry_at': 0}
        return entry

    def _start(self, graph, entry):
        if self.closed or (self.thread is not None and self.thread.is_alive()):
            return
        if not background_refresh_enabled():
            return
        if time.monotonic() < entry['retry_at']:
            return
        self.thread = Thread(target=Context().run, args=(self._refresh, graph, entry),
                             name='scoreboard-observation', daemon=True)
        try:
            self.thread.start()
        except (RuntimeError, OSError):
            self.thread = None

    def _refresh(self, graph, entry):
        try:
            report = compute_native(graph)
        except Exception as exc:
            # Keep the last good report; record why this refresh failed.
            code = str(getattr(exc, 'code', '') or exc or type(exc).__name__)[:200]
            with self.lock:
                entry.update(error=dict(code=code, at=datetime.now(timezone.utc).isoformat()),
                             retry_at=time.monotonic() + RETRY_SECONDS)
            return
        with self.lock:
            if not self.closed:
                entry.update(report=report, published=time.monotonic(), error=None, retry_at=0,
                             observed_at=datetime.now(timezone.utc).isoformat())

    def close(self):
        # A refresh can run for tens of seconds and is never joined on
        # shutdown; closed prevents it from publishing afterward.
        with self.lock:
            self.closed = True


@budgeted('report')
def compute_native(graph):
    from agentos.scoreboard import compute, _infra_code
    # This private disposable file is a report input, never live authority.
    from .report_snapshot import report_directory, report_temp_root
    with report_directory('aos-scoreboard-', report_temp_root()) as directory:
        path = Path(directory) / 'report.sqlite3'
        with read_scope(graph) as conn:
            rows = conn.execute('SELECT a.error_code,j.meta,j.request_ref FROM jobs j JOIN job_attempts a '
                'ON a.workspace_id=j.workspace_id AND a.job_id=j.id WHERE j.workspace_id=%s AND j.project_id=%s '
                "AND a.status='error' AND j.kind IN ('new_idea','plan_queued_idea')",
                (graph.scope.workspace, graph.project)).fetchall()
            failures = []
            for row in rows:
                if not _infra_code(str(row['error_code'] or '')):
                    continue
                meta = row['meta'] or {}
                request = graph.blobs.read_json(row['request_ref']) if row['request_ref'] else {}
                engine = meta.get('engine') or request.get('engine') or 'unknown'
                failures.append(engine.strip() if isinstance(engine, str) and engine.strip() else 'unknown')
            export_snapshot(graph.state_root, path, graph=graph)
        with closing(Graph.open_readonly(path, cache_limit=32)) as snapshot:
            snapshot.operational().execute(_REPORT_NODES_VIEW_SQL)
            snapshot._native_planning_failures = failures
            snapshot._native_state_root = graph.state_root
            missions = [dict(row) for row in snapshot.operational().execute('SELECT * FROM missions')]
            report = compute(snapshot, missions)
            # Planning reads these instead of scoring missions while a job waits.
            try:
                from agentos.engine_score import build_score_table
                from agentos.oracle.planner import _recent_history
                from agentos.ids import utc_now
                report['engine_score_rows'] = build_score_table(
                    snapshot, _recent_history(missions), now=utc_now())['rows']
            except Exception:
                report['engine_score_rows'] = []
            return report
