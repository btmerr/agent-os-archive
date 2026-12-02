"""Explicit, in-memory capture of replayable SQL from hermetic tests.

A test opens ``capture(connection)``; until it exits, every measured cursor
execution on that connection is recorded with its executable SQL, typed
bindings, repository-relative call sites and outcome. Nothing is captured
unless a session is attached, and nothing reaches production metrics, logs or
exception diagnostics: the session lives only in the caller's memory, the
connection forgets it on exit, and capture faults become explicit incomplete
reasons on the record instead of errors in the execution path.

Grouping keys on the exact executable SQL text, cursor kind and binding
types. It never normalizes literals, identifiers or whitespace, so statements
whose plans may differ are never merged.
"""

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
import datetime
import decimal
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import uuid

#: Connection attribute ``metrics_cursor`` reads; absent means capture is off.
ATTRIBUTE = 'sql_capture'
REPO_ROOT = Path(__file__).resolve().parents[2]
SCALARS = (type(None), bool, int, float, str, bytes, decimal.Decimal, datetime.date,
           datetime.datetime, datetime.time, datetime.timedelta, uuid.UUID)
# The query cost guard's shape recorder wraps the measured cursor in test
# runs; its frame passes statements along like the cursor's own.
_INTERNAL = frozenset([*(os.path.realpath(Path(__file__).with_name(name))
                         for name in ('sql_capture.py', 'metrics_cursor.py')),
                       os.path.realpath(REPO_ROOT / 'tools' / 'query_shape_capture.py')])
_ATTACH = threading.Lock()


class CaptureError(RuntimeError):
    """A capture session cannot be attached to this connection."""


class _Unsupported(Exception):
    """Parameters in a shape the capture does not replay; the message is a type name."""


@dataclass(frozen=True)
class Site:
    """One repository frame on the path that issued a statement."""

    path: str
    line: int
    function: str


@dataclass(frozen=True)
class Binding:
    """One bound value with its type; ``supported`` is false when it is not replayable."""

    type: str
    value: object = field(repr=False)
    supported: bool = True


@dataclass(frozen=True)
class Execution:
    """One cursor ``execute`` or ``executemany`` call, in session order.

    ``bindings`` holds one binding set per statement the call ran: a single
    set for ``execute`` and each set the driver consumed for ``executemany``.
    A set is ``None`` (no parameters), a tuple of positional bindings, or a
    dict of named bindings. ``incomplete`` names every reason the record is
    not fully replayable; an empty tuple means it is.
    """

    seq: int
    method: str
    cursor: str
    sql: str | None = field(repr=False)
    form: str
    bindings: tuple = field(repr=False)
    sites: tuple[Site, ...]
    outcome: str
    sqlstate: str | None
    error: str | None
    status: str | None
    rowcount: int | None
    incomplete: tuple[str, ...]

    @property
    def complete(self):
        return not self.incomplete


@dataclass(frozen=True)
class Group:
    """Executions of one executable template with one binding type signature.

    ``occurrences`` are ``(seq, binding set index)`` pairs, every one kept;
    the index is ``None`` for an ``executemany`` that bound nothing.
    ``sites`` are the distinct call site chains in first-seen order.
    """

    key: str
    sql: str | None = field(repr=False)
    cursor: str
    signature: tuple | None
    occurrences: tuple[tuple[int, int | None], ...]
    sites: tuple[tuple[Site, ...], ...]
    complete: bool


def _class_name(kind):
    return kind.__qualname__ if kind.__module__ == 'builtins' else f'{kind.__module__}.{kind.__qualname__}'


def _type_name(value):
    name = _class_name(type(value))
    if isinstance(value, (list, tuple)):
        name += '[' + '|'.join(sorted({_type_name(item) for item in value})) + ']'
    return name


def _copy(value):
    """A detached copy of ``value`` and whether every part of it is replayable."""
    if isinstance(value, SCALARS):
        return value, True
    if isinstance(value, (list, tuple)):
        items = [_copy(item) for item in value]
        copied = [item for item, _ in items]
        return (copied if isinstance(value, list) else tuple(copied)), all(ok for _, ok in items)
    if isinstance(value, dict):
        items = {key: _copy(item) for key, item in value.items()}
        return ({key: item for key, (item, _) in items.items()},
                all(type(key) is str and ok for key, (_, ok) in items.items()))
    if type(value).__module__.startswith('psycopg') and hasattr(value, 'obj'):
        return _copy(value.obj)
    return None, False


def _binding(value):
    copied, supported = _copy(value)
    return Binding(_type_name(value), copied, supported)


def _binding_set(params):
    if params is None:
        return None
    if isinstance(params, Mapping):
        if any(type(name) is not str for name in params):
            raise _Unsupported('non_string_parameter_name')
        return {name: _binding(value) for name, value in params.items()}
    if isinstance(params, Sequence) and not isinstance(params, (str, bytes)):
        return tuple(_binding(value) for value in params)
    raise _Unsupported(_type_name(params))


def _unsupported(bindings):
    values = bindings.values() if isinstance(bindings, dict) else bindings or ()
    return any(not binding.supported for binding in values)


def signature(bindings):
    """The binding types of one set, the part of a group key that is not SQL."""
    if bindings is None:
        return None
    if isinstance(bindings, dict):
        return ('named', tuple((name, bindings[name].type) for name in sorted(bindings)))
    return ('positional', tuple(binding.type for binding in bindings))


def _render(query, cursor):
    """The executable SQL text and the form the caller passed it in."""
    if isinstance(query, str):
        return query, 'str'
    if isinstance(query, bytes):
        encoding = getattr(getattr(cursor.connection, 'info', None), 'encoding', 'utf-8')
        return query.decode(encoding), 'bytes'
    if callable(getattr(query, 'as_string', None)):
        # A real cursor adapts literals as the driver will; inert test
        # cursors use psycopg's documented context-free rendering.
        rendered = query.as_string(cursor if hasattr(cursor, 'adapters') else None)
        return (rendered if type(rendered) is str else None), 'composed'
    return None, _type_name(query)


@lru_cache(maxsize=4096)
def _relative(filename, root):
    if not os.path.isabs(filename):
        return None
    real = os.path.realpath(filename)
    path = os.path.relpath(real, root)
    if real in _INTERNAL or path == '..' or path.startswith('..' + os.sep):
        return None
    return path.replace(os.sep, '/')


def _sites(root):
    frame, sites = sys._getframe(1), []
    try:
        while frame is not None:
            path = _relative(frame.f_code.co_filename, root)
            if path is not None:
                sites.append(Site(path, frame.f_lineno, frame.f_code.co_name))
            frame = frame.f_back
        return tuple(sites)
    finally:
        del frame


class _Pending:
    """An execution in flight; the session snapshots it into an ``Execution``."""

    def __init__(self, session, seq, method, cursor, args, kwargs):
        self.session, self.seq, self.method, self.cursor = session, seq, method, cursor
        self.args, self.kwargs = args, kwargs
        self.sql, self.form, self.sites, self.bindings, self.reasons = None, 'unknown', (), [], []
        self.outcome, self.sqlstate, self.error, self.status, self.rowcount = 'pending', None, None, None, None
        self.exhausted = None

    def fault(self, stage, exc):
        # Only the exception type: its message could carry SQL or values.
        self.reasons.append(f'capture_error:{stage}:{type(exc).__name__}')

    def bind(self, params):
        try:
            bindings = _binding_set(params)
        except _Unsupported as exc:
            bindings = None
            self.reasons.append(f'unsupported_params:{exc}')
        except Exception as exc:
            bindings = None
            self.fault('bindings', exc)
        else:
            if _unsupported(bindings):
                self.reasons.append(f'unsupported_binding:{len(self.bindings)}')
        with self.session.lock:
            self.bindings.append(bindings)

    def batch(self, params_seq):
        """Yield each set to the driver once, recording it as it is consumed."""
        self.exhausted = False
        for params in params_seq:
            if not self.session.closed:
                self.bind(params)
            yield params
        self.exhausted = True

    def finish(self, cursor, failed, sqlstate, error):
        with self.session.lock:
            if self.session.closed:
                return
            self.args = self.kwargs = None
            self.outcome, self.sqlstate = ('error' if failed else 'ok'), sqlstate
            self.error = _class_name(error) if failed and isinstance(error, type) else None
            if self.exhausted is False or (self.method == 'executemany' and failed and self.bindings):
                self.reasons.append('interrupted_batch')
            if not failed:
                try:
                    self.status, self.rowcount = cursor.statusmessage, cursor.rowcount
                except Exception as exc:
                    self.fault('outcome', exc)

    def snapshot(self):
        reasons = list(self.reasons)
        if self.outcome == 'pending':
            reasons.append('unfinished_at_session_exit')
        return Execution(
            seq=self.seq, method=self.method, cursor=self.cursor, sql=self.sql, form=self.form,
            bindings=tuple(self.bindings), sites=self.sites, outcome=self.outcome,
            sqlstate=self.sqlstate, error=self.error, status=self.status, rowcount=self.rowcount,
            incomplete=tuple(dict.fromkeys(reasons)))


class Session:
    """The executions captured on one connection, kept only in memory."""

    def __init__(self, root=REPO_ROOT):
        self.root = os.path.realpath(root)
        self.lock = threading.Lock()
        self.closed = False
        self._pending, self._final, self._next = [], None, 0

    def begin(self, cursor, method, query, args, kwargs):
        """Record a starting execution and return the arguments the driver gets.

        Never raises: a capture fault is an incomplete reason on the record.
        """
        method = method.__name__
        pending = _Pending(self, None, method, getattr(cursor, 'capture_kind', 'client'), args, kwargs)
        try:
            pending.sites = _sites(self.root)
        except Exception as exc:
            pending.fault('sites', exc)
        if not pending.sites:
            pending.reasons.append('no_repository_site')
        try:
            pending.sql, pending.form = _render(query, cursor)
        except Exception as exc:
            pending.fault('sql', exc)
        else:
            if pending.sql is None:
                pending.reasons.append(f'unsupported_sql:{pending.form}')
        if method == 'executemany':
            self._wrap_batch(pending, args, kwargs)
        else:
            pending.bind(args[0] if args else kwargs.get('params'))
        with self.lock:
            if self.closed:
                return None
            pending.seq, self._next = self._next, self._next + 1
            self._pending.append(pending)
        return pending

    def _wrap_batch(self, pending, args, kwargs):
        # Even a driver that returns or fails before its first next() has
        # interrupted the batch; creating a generator does not start it.
        pending.exhausted = False
        if args:
            pending.args = (pending.batch(args[0]),) + tuple(args[1:])
        elif 'params_seq' in kwargs:
            pending.kwargs = {**kwargs, 'params_seq': pending.batch(kwargs['params_seq'])}
        else:
            pending.exhausted = None
            pending.reasons.append('unsupported_params:missing')

    @property
    def records(self):
        """Every execution so far, in the order each started."""
        with self.lock:
            if self._final is not None:
                return self._final
            return tuple(pending.snapshot() for pending in self._pending)

    def groups(self):
        return group(self.records)

    def close(self):
        """Freeze the records and drop every reference to in-flight state."""
        with self.lock:
            if self._final is None:
                self._final = tuple(pending.snapshot() for pending in self._pending)
            self.closed, self._pending = True, []


def group(records):
    """Deterministic groups of identical executable templates, in first-seen order.

    Executions whose SQL could not be captured each form their own group, so
    an unsupported statement is never merged with anything.
    """
    groups = {}
    for record in records:
        for index, bindings in (enumerate(record.bindings) if record.bindings else [(None, None)]):
            types = signature(bindings)
            identity = ([record.sql, record.cursor, types] if record.sql is not None
                        else ['unsupported', record.seq])
            key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]
            entry = groups.setdefault(key, {
                'sql': record.sql, 'cursor': record.cursor, 'signature': types,
                'occurrences': [], 'sites': {}, 'complete': True})
            entry['occurrences'].append((record.seq, index))
            entry['sites'].setdefault(record.sites, None)
            entry['complete'] = entry['complete'] and record.complete
    return tuple(Group(key=key, sql=entry['sql'], cursor=entry['cursor'], signature=entry['signature'],
                       occurrences=tuple(entry['occurrences']), sites=tuple(entry['sites']),
                       complete=entry['complete'])
                 for key, entry in groups.items())


@contextmanager
def capture(connection, *, root=REPO_ROOT):
    """Capture this connection's measured executions until the block exits."""
    session = Session(root)
    with _ATTACH:
        if getattr(connection, ATTRIBUTE, None) is not None:
            raise CaptureError('connection already has a capture session')
        setattr(connection, ATTRIBUTE, session)
    try:
        yield session
    finally:
        with _ATTACH:
            if getattr(connection, ATTRIBUTE, None) is session:
                delattr(connection, ATTRIBUTE)
        session.close()
