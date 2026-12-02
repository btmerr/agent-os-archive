"""Psycopg cursor subclasses preserving native and named cursor behavior."""

import time

from psycopg import Cursor, ServerCursor
from psycopg_pool import ConnectionPool, PoolTimeout


class MeasuredPool(ConnectionPool):
    def __init__(self, *args, metrics, **kwargs):
        self.query_metrics = metrics
        super().__init__(*args, **kwargs)

    def getconn(self, timeout=None):
        from .read_budget import remaining
        seconds = remaining()
        if seconds is not None:
            timeout = min(seconds, timeout if timeout is not None else self.timeout)
        try:
            return super().getconn(timeout=timeout)
        except PoolTimeout:
            self.query_metrics.acquisition_timeout()
            raise


class MeasuredCursor:
    #: How an attached sql_capture session labels this cursor's executions.
    capture_kind = 'client'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._metric_label = None

    def _execute_measured(self, method, query, *args, **kwargs):
        from .query_pages import observe
        from .read_budget import remaining
        remaining()
        observe(self.connection, self, query)
        metrics = self.connection.query_metrics
        self._metric_label = metrics.label(query)
        # Test-only capture: absent unless a test attached a session to this
        # connection, and kept apart from the production metrics below.
        session = getattr(self.connection, 'sql_capture', None)
        captured = session.begin(self, method, query, args, kwargs) if session is not None else None
        if captured is not None:
            args, kwargs = captured.args, captured.kwargs
        started = time.perf_counter()
        failed, state, error = False, None, None
        try:
            return method(query, *args, **kwargs)
        except BaseException as exc:
            failed, state, error = True, getattr(exc, 'sqlstate', None), type(exc)
            raise
        finally:
            status = (self.statusmessage or '').split(' ', 1)[0] if not failed else ''
            count = max(0, self.rowcount) if not failed else 0
            metrics.record(self._metric_label, elapsed=time.perf_counter() - started,
                failed=failed, sqlstate=state, result_rows=count if status == 'SELECT' else 0,
                affected_rows=count if status in ('INSERT', 'UPDATE', 'DELETE', 'MERGE') else 0)
            if captured is not None:
                captured.finish(self, failed, state, error)

    def execute(self, query, *args, **kwargs):
        return self._execute_measured(super().execute, query, *args, **kwargs)

    def executemany(self, query, *args, **kwargs):
        return self._execute_measured(super().executemany, query, *args, **kwargs)

    def _fetch_measured(self, method, *args, many=False):
        from .read_budget import remaining
        remaining()
        label = self._metric_label
        if label is None:
            return method(*args)
        started = time.perf_counter()
        failed, state, count = False, None, 0
        try:
            result = method(*args)
            count = len(result) if many else int(result is not None)
            return result
        except StopIteration:
            raise
        except BaseException as exc:
            failed, state = True, getattr(exc, 'sqlstate', None)
            raise
        finally:
            self.connection.query_metrics.record(label, elapsed=time.perf_counter() - started,
                fetch=True, failed=failed, sqlstate=state, rows=count)

    def fetchone(self):
        return self._fetch_measured(super().fetchone)

    def fetchmany(self, size=0):
        return self._fetch_measured(super().fetchmany, size, many=True)

    def fetchall(self):
        return self._fetch_measured(super().fetchall, many=True)

    def __next__(self):
        return self._fetch_measured(super().__next__)


class ClientCursor(MeasuredCursor, Cursor):
    pass


class StreamingCursor(MeasuredCursor, ServerCursor):
    capture_kind = 'named'


def configure(conn, metrics):
    conn.query_metrics = metrics
    conn.cursor_factory = ClientCursor
    conn.server_cursor_factory = StreamingCursor
