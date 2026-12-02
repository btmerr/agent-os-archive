"""Shared bounded renewal thread for native workers; domain callbacks own authority."""

import threading

from .database import StorageError, commit_order_busy

_LOCK_CONFLICTS = frozenset({"LockNotAvailable", "SerializationFailure"})


def _named(exc, names):
    """True when ``exc`` is one of the psycopg error classes, or a subclass."""
    return any(cls.__name__ in names for cls in type(exc).__mro__)


def commit_order_lock_wait(exc):
    """A commit-order lock wait a lease renewal may retry on its next pulse.

    ``LockNotAvailable`` and ``SerializationFailure`` are short writer
    conflicts. ``QueryCanceled`` is the same wait when the statement timeout
    expires while PostgreSQL locks ``journal_heads``, and it is also a cancel
    of some other statement. The database sets ``agentos_commit_order_busy``
    only around that row lock (``_commit_order_wait``). A cancel without that
    marker is not a lock wait and must propagate. The check uses the class
    name so the decision does not import the database driver.
    """
    if _named(exc, _LOCK_CONFLICTS):
        return True
    return _named(exc, frozenset({"QueryCanceled"})) and commit_order_busy(exc)


class WorkerLease:
    def __init__(self, *, pulse, seconds, name, stop_error):
        self.pulse, self.seconds, self.stop_error = pulse, seconds, stop_error
        self.done, self.lost = threading.Event(), None
        self.thread = threading.Thread(target=self._run, daemon=True, name=name)
        self.started = False

    def start(self):
        self.thread.start()
        self.started = True

    def stop(self):
        self.done.set()
        if self.started:
            self.thread.join(timeout=10)
            if self.thread.is_alive():
                raise StorageError(self.stop_error)

    def check(self):
        if self.lost is not None:
            raise self.lost

    def _run(self):
        while not self.done.wait(min(5, self.seconds / 3)):
            try:
                self.pulse()
            except Exception as exc:
                self.lost = exc
                return
