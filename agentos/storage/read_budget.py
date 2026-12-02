"""HTTP read context and opt-in cooperative deadlines for explicit callers."""

from contextlib import contextmanager
from contextvars import ContextVar
import time

_deadline = ContextVar('agentos_read_deadline', default=None)
_request = ContextVar('agentos_http_read', default=False)


def in_request():
    return _request.get()


@contextmanager
def request_read():
    """Keep cold projection builds outside HTTP without imposing a timer."""
    token = _request.set(True)
    try:
        yield
    finally:
        _request.reset(token)


class ReadBudgetExceeded(RuntimeError):
    code = 'read_budget_exceeded'
    detail = 'The read took too long. Try again.'


def unavailable(exc):
    from psycopg import OperationalError
    from psycopg.errors import TransactionTimeout
    from psycopg_pool import PoolTimeout
    return (isinstance(exc, (ReadBudgetExceeded, OperationalError, PoolTimeout, TransactionTimeout))
            or str(exc) == 'storage.work_projection_pending')


def remaining():
    deadline = _deadline.get()
    if deadline is None:
        return None
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise ReadBudgetExceeded()
    return seconds


@contextmanager
def read_budget(seconds):
    if seconds <= 0:
        raise ValueError('storage.invalid_read_budget')
    previous = _deadline.get()
    deadline = time.monotonic() + seconds
    token = _deadline.set(min(previous, deadline) if previous is not None else deadline)
    try:
        yield
    finally:
        _deadline.reset(token)
