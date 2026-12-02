"""Bounded, secret-free cursor aggregates; no spans or SQL text are retained."""

from contextlib import contextmanager
import hashlib
import sys
import threading
import time

LABEL_LIMIT = 96
TOP_LIMIT = 10
COUNTERS = ('calls', 'failures', 'execute_ms', 'max_execute_ms', 'fetch_calls',
            'fetch_failures', 'fetch_ms', 'fetched_rows', 'result_rows', 'affected_rows',
            'lock_unavailable', 'query_canceled')


def template_identity(query):
    """Only caller code constants qualify; composed/dynamic SQL uses one bucket.

    Inspect bounded code metadata, never locals/parameters. No SQL parser,
    source-file reads, unbounded cache, or retained query strings are needed.
    """
    if type(query) is not str or len(query) > 16384:
        return 'other'
    frame = sys._getframe(1)
    try:
        for _ in range(8):
            if frame is None:
                break
            if any(type(value) is str and value == query for value in frame.f_code.co_consts):
                return 'template:' + hashlib.sha256(query.encode('utf-8', 'surrogatepass')).hexdigest()[:24]
            frame = frame.f_back
        return 'other'
    finally:
        del frame


class QueryMetrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.local = threading.local()
        self.rows = {'other': dict.fromkeys(COUNTERS, 0)}
        self.started_at = time.time()
        self.pool_timeouts = 0

    def acquisition_timeout(self):
        with self.lock:
            self.pool_timeouts += 1

    @contextmanager
    def suspended(self):
        previous = getattr(self.local, 'suspended', False)
        self.local.suspended = True
        try:
            yield
        finally:
            self.local.suspended = previous

    def label(self, query):
        if getattr(self.local, 'suspended', False):
            return None
        label = template_identity(query)
        with self.lock:
            if label not in self.rows:
                if len(self.rows) >= LABEL_LIMIT:
                    return 'other'
                self.rows[label] = dict.fromkeys(COUNTERS, 0)
        return label

    def record(self, label, *, elapsed, fetch=False, failed=False, sqlstate=None,
               rows=0, result_rows=0, affected_rows=0):
        if label is None:
            return
        with self.lock:
            row = self.rows.get(label, self.rows['other'])
            row['fetch_calls' if fetch else 'calls'] += 1
            row['fetch_failures' if fetch else 'failures'] += int(failed)
            row['fetch_ms' if fetch else 'execute_ms'] += elapsed * 1000
            if not fetch:
                row['max_execute_ms'] = max(row['max_execute_ms'], elapsed * 1000)
            row['fetched_rows'] += rows
            row['result_rows'] += result_rows
            row['affected_rows'] += affected_rows
            row['lock_unavailable'] += int(sqlstate == '55P03')
            row['query_canceled'] += int(sqlstate == '57014')

    def snapshot(self):
        with self.lock:
            rows = [dict(identity=key, **value) for key, value in self.rows.items()]
        for row in rows:
            row['mean_execute_ms'] = row['execute_ms'] / row['calls'] if row['calls'] else None
        totals = {key: sum(row[key] for row in rows) for key in COUNTERS}
        totals['max_execute_ms'] = max(row['max_execute_ms'] for row in rows)
        totals['mean_execute_ms'] = totals['execute_ms'] / totals['calls'] if totals['calls'] else None
        return dict(since=self.started_at, totals=totals, labels=len(rows), label_limit=LABEL_LIMIT,
            top_slow=sorted(rows, key=lambda row: row['max_execute_ms'], reverse=True)[:TOP_LIMIT],
            top_frequent=sorted(rows, key=lambda row: row['calls'], reverse=True)[:TOP_LIMIT])
