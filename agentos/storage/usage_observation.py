"""Incremental, scoped usage observations; HTTP reads never scan the ledger."""

from contextvars import Context
from copy import deepcopy
from datetime import datetime, timezone
import heapq
import json
from threading import Lock, Thread
import time

from agentos.usage import normalize_usage_observation, parse_timestamp
from .database import StorageError, require_project
from .integrity_background import close_observation

WINDOWS = {'last_5_hours': 5*3600, 'last_7_days': 7*24*3600}
INTERVAL = 30
DIMENSIONS = {'engines': 'engine', 'hosts': 'execution_host', 'models': 'effective_model'}


def empty():
    return dict(record_count=0, observed_tokens=0, observed_cost_usd=0.0,
                unknown_token_records=0, unknown_cost_records=0)


class BurnState:
    def __init__(self):
        self.position = 0
        self.at = 0
        self.tables = {dimension: {} for dimension in DIMENSIONS}
        self.expiring = {name: [] for name in WINDOWS}

    def _change(self, table, name, window, delta, sign=1):
        bucket = table[name][window]
        for key, value in delta.items():
            bucket[key] += sign*value
        if bucket['record_count'] == bucket['unknown_cost_records']:
            bucket['observed_cost_usd'] = 0.0

    def include(self, row, now):
        payload = json.loads(row['payload'])
        if payload.get('kind') != 'run.usage':
            return
        keys = {}
        for dimension, field in DIMENSIONS.items():
            raw = payload.get(field)
            name = (raw.strip() if isinstance(raw, str) else '') or 'unknown'
            keys[dimension] = name
            table = self.tables[dimension]
            if name not in table:
                table[name] = {window: empty() for window in ('all_time', *WINDOWS)}
        value = normalize_usage_observation(payload)
        delta = dict(record_count=1, observed_tokens=value.tokens or 0, observed_cost_usd=value.cost_usd or 0.0,
                     unknown_token_records=int(value.tokens is None), unknown_cost_records=int(value.cost_usd is None))
        for dimension, name in keys.items():
            self._change(self.tables[dimension], name, 'all_time', delta)
        stamp = parse_timestamp(payload.get('at', payload.get('timestamp'))) or parse_timestamp(row['created_at'])
        if stamp is None:
            return
        seconds = stamp.timestamp()
        for window, duration in WINDOWS.items():
            if seconds >= now-duration:
                for dimension, name in keys.items():
                    self._change(self.tables[dimension], name, window, delta)
                    heapq.heappush(self.expiring[window], (seconds, row['id'], dimension, name, delta))

    def expire(self, now):
        for window, duration in WINDOWS.items():
            heap = self.expiring[window]
            while heap and heap[0][0] < now-duration:
                _, _, dimension, name, delta = heapq.heappop(heap)
                self._change(self.tables[dimension], name, window, delta, -1)
        self.at = now

    def value(self):
        return {dimension: {name: deepcopy(windows) for name, windows in sorted(table.items())}
                for dimension, table in self.tables.items()}


class UsageObservations:
    def __init__(self):
        self.lock = Lock()
        self.entries = {}
        self.closed = False
        self.thread = None
        self.connection = None

    def observe(self, graph, position):
        key = (graph.scope, graph.project)
        with self.lock:
            entry = self.entries.get(key)
            age = time.monotonic() - entry['published'] if entry and entry.get('report') else None
            report = deepcopy(entry['report']) if age is not None else None
            stale = report is None or report['source_position'] != position or age >= INTERVAL
            if stale and not self.closed and (self.thread is None or not self.thread.is_alive()):
                if entry is None:
                    if len(self.entries) >= 32:
                        self.entries.pop(next(iter(self.entries)))
                    entry = self.entries[key] = {'state': BurnState(), 'next_at': 0}
                if time.monotonic() >= entry['next_at']:
                    entry['next_at'] = time.monotonic()+5
                    self.thread = Thread(target=Context().run, args=(self._refresh, graph, entry),
                                         name='usage-observation', daemon=True)
                    try:
                        self.thread.start()
                    except (RuntimeError, OSError):
                        self.thread = None
            if report is None:
                error = entry.get('error') if entry else None
                return dict(available=False, stale=True, value=None, state='failed' if error else 'warming',
                            error={'code': 'usage_observation_failed', 'detail': error['code']} if error
                            else {'code': 'usage_observation_pending'})
            return dict(available=True, stale=stale, state='stale' if stale else 'ready',
                        value=report['value'], observed_at=report['observed_at'],
                        source_position=report['source_position'], current_position=position, age_seconds=round(age, 3),
                        coverage='authorized_project_usage_events', error=None, refresh_error=deepcopy(entry.get('error')))

    def _refresh(self, graph, entry):
        try:
            state = entry['state']
            now = time.time()
            if now < state.at:
                state = BurnState()
            with graph.database.transaction(graph.scope, snapshot=True) as conn:
                require_project(conn, graph.scope, graph.project)
                with self.lock:
                    if self.closed:
                        return
                    self.connection = conn
                position = _position(conn, graph)
                if position < state.position:
                    state = BurnState()
                state.expire(now)
                with conn.cursor(name='usage_observation') as cursor:
                    cursor.execute("SELECT id,payload,created_at FROM graph_nodes WHERE workspace_id=%s "
                        "AND project_id=%s AND type='Event' AND source_order>%s AND source_order<=%s "
                        "AND (query_kind=md5('run.usage') OR query_payload IS NULL) ORDER BY source_order",
                        (graph.scope.workspace, graph.project, state.position, position))
                    while rows := cursor.fetchmany(250):
                        with self.lock:
                            if self.closed:
                                return
                        for row in rows:
                            state.include(row, now)
                state.expire(now)
            # Permissions were held for all input reads. Future cache reads
            # repeat the project check, including after revocation.
            state.position = position
            report = dict(value=state.value(), source_position=position,
                          observed_at=datetime.fromtimestamp(now, timezone.utc).isoformat())
            with self.lock:
                if not self.closed:
                    entry.update(state=state, report=report, published=time.monotonic(), error=None)
        except Exception as exc:
            # A partial incremental update is not a publishable checkpoint.
            with self.lock:
                entry['state'] = BurnState()
                entry['error'] = {'code': str(getattr(exc, 'code', None) or str(exc) or type(exc).__name__)[:200],
                                  'at': datetime.now(timezone.utc).isoformat()}
        finally:
            with self.lock:
                self.connection = None

    def close(self):
        close_observation(self)


def _position(conn, graph):
    return conn.execute('SELECT coalesce(max(source_order),0) AS position FROM graph_nodes '
        'WHERE workspace_id=%s AND project_id=%s', (graph.scope.workspace, graph.project)).fetchone()['position']


def resource(graph):
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        return graph.database.usage_observations.observe(graph, _position(conn, graph))


def send_burn(request, graph):
    observation = resource(graph)
    if not observation['available']:
        return request._send_json(observation, status=503)
    value = observation.pop('value')
    return request._send_json({**value, 'observation': observation})


def schedule(graph):
    try:
        resource(graph)
    except Exception:
        # Diagnostics availability must not stop worker supervision.
        pass
