"""Bounded PostgreSQL pool with transaction-local authenticated scope."""

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import errno
from functools import lru_cache, partial
import hashlib
import json
import os
import re
import sys
from threading import Lock, current_thread, local
import time
from uuid import UUID, uuid4


class StorageError(RuntimeError):
    """Stable secret-free rejection code."""


# Lock-hold evidence (corpus/plans/2026-10-09-architecture-for-speed-and-autonomy.md,
# section 0, step 1). Every writer in a workspace queues behind the holder of
# the commit-order lock, so a long hold is recorded with the code path that
# took the lock. The record holds file:line:function only, never SQL or values.
COMMIT_ORDER_HOLD_WARN_SECONDS = 2.0
_HOLD_STACK_FRAMES = 12
_long_holds = deque(maxlen=200)
_long_holds_lock = Lock()
_strict_hold_bounds = ()
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))) + os.sep
_THIS_FILE = os.path.abspath(__file__)
_source_paths = {}
_PLAIN_NAME = re.compile(r'[A-Za-z_]{1,19}')
_IDENTIFIER_RUN = re.compile(r'[0-9A-Za-z_-]{8,}')
_DIGIT = re.compile(r'[0-9]')


def _redact_identifier(match):
    run = match.group()
    return '<id>' if len(run) >= 20 or _DIGIT.search(run) else run


def _source_path(filename):
    """The repository-relative path of an Agent OS source file, else None."""
    try:
        return _source_paths[filename]
    except KeyError:
        pass
    path = os.path.abspath(filename)
    relative = path[len(_ROOT):] if path.startswith(_ROOT) and path != _THIS_FILE else None
    if relative is not None and (relative.startswith('.') or 'site-packages' in relative):
        relative = None
    _source_paths[filename] = relative
    return relative


def _caller_stack():
    """The innermost Agent OS frames that led here, as file:line:function."""
    frames, frame = [], sys._getframe(2)
    while frame is not None and len(frames) < _HOLD_STACK_FRAMES:
        where = _source_path(frame.f_code.co_filename)
        if where is not None:
            frames.append(f'{where}:{frame.f_lineno}:{frame.f_code.co_name}')
        frame = frame.f_back
    return tuple(frames)


@lru_cache(maxsize=256)
def _safe_thread_name(name):
    """A thread name without identifiers: some names carry a live claim token.

    The part before the first dash stays only when it is fewer than 20 plain
    letters. After the first dash, a run of 8 or more letters, digits, dashes
    or underscores becomes ``<id>`` when it contains a digit or is 20 or more
    characters long; plain words such as ``watchdog`` stay. Callers truncate
    only after this, so a cut can never leave a short piece of a token behind.
    """
    head, dash, rest = str(name).partition('-')
    if not _PLAIN_NAME.fullmatch(head):
        head = '<id>'
    safe = head + dash + _IDENTIFIER_RUN.sub(_redact_identifier, rest)
    return ''.join(ch if ch.isprintable() else '?' for ch in safe)[:80]


def _note_commit_order_hold(conn, waited_from, acquired):
    """Start a held interval when this transaction takes the commit-order lock.

    The interval belongs to the transaction depth that took the lock. A
    rollback of that depth releases the lock and ends the interval; a later
    retake starts a new one. ``_transaction_ended`` closes intervals.
    """
    hold = getattr(conn, '_agentos_commit_order_hold', None)
    depth = getattr(conn, '_num_transactions', None) or 1
    if hold is None:
        if not isinstance(getattr(conn, '_agentos_checked', None), dict):
            return
        hold = conn._agentos_commit_order_hold = {
            'since': None, 'depth': None, 'held': 0.0, 'wait': 0.0,
            'thread': current_thread().name, 'stack': _caller_stack(),
            'budget': getattr(conn, '_agentos_budget', None)}
    hold['wait'] += acquired - waited_from
    if hold['since'] is None:
        hold['since'], hold['depth'] = acquired, depth
    else:
        hold['depth'] = min(hold['depth'], depth)


def _transaction_ended(conn, depth, *, rolled_back):
    """Close the held interval when the block that owns the lock ends."""
    hold = getattr(conn, '_agentos_commit_order_hold', None)
    if hold is None or hold['since'] is None or hold['depth'] < depth:
        return
    if rolled_back or depth == 1:
        hold['held'] += time.monotonic() - hold['since']
        hold['since'] = hold['depth'] = None
    else:
        # A released savepoint hands its row locks to the enclosing block.
        hold['depth'] = depth - 1
    if depth == 1:
        conn._agentos_commit_order_hold = None


_connection_class = None


def _tracking_connection_class():
    """psycopg's Connection, telling the hold evidence when each block ends."""
    global _connection_class
    if _connection_class is None:
        from psycopg import Connection

        class TrackingConnection(Connection):
            @contextmanager
            def transaction(self, savepoint_name=None, force_rollback=False):
                depth = (self._num_transactions or 0) + 1
                clean = False
                try:
                    with super().transaction(savepoint_name, force_rollback) as tx:
                        yield tx
                        clean = not force_rollback
                finally:
                    _transaction_ended(self, depth, rolled_back=not clean)
        _connection_class = TrackingConnection
    return _connection_class


@contextmanager
def _disk_full_named():
    """Raise storage.disk_full for a write that ran out of space; pass every other error.

    PostgreSQL reports a full disk as SQLSTATE 53100 and a local file write
    as OSError ENOSPC. The original error stays the cause.
    """
    try:
        yield
    except Exception as exc:
        if (isinstance(exc, OSError) and exc.errno == errno.ENOSPC
                or hasattr(exc, 'sqlstate') and exc.sqlstate == '53100'):
            raise StorageError('storage.disk_full') from exc
        raise


class _HoldMeasure:
    """Report one outermost transaction's hold once it has ended."""

    hold = None

    def __init__(self, root=None):
        self.root = root

    def __enter__(self):
        return self

    def __exit__(self, kind, error, trace):
        hold = self.hold
        if hold is not None:
            held = hold['held']
            if hold['since'] is not None:
                # The connection did not report its commit; end the hold now.
                held += time.monotonic() - hold['since']
            _finish_commit_order_hold(hold, held, rolled_back=kind is not None, root=self.root)
        return False


def long_hold_persist_seconds():
    """Holds longer than the interactive statement budget are written to disk."""
    from agentos import policy

    return max(COMMIT_ORDER_HOLD_WARN_SECONDS, policy.get_int('database.budget.interactive_statement_ms') / 1000)


def _finish_commit_order_hold(hold, held, *, rolled_back, root=None):
    if held > COMMIT_ORDER_HOLD_WARN_SECONDS:
        stack = hold['stack']
        caller = next((frame for frame in stack if not frame.startswith('agentos/storage/')), None)
        record = {'held_seconds': round(held, 3), 'wait_seconds': round(hold['wait'], 3),
                  'thread': _safe_thread_name(hold['thread']), 'stack': stack,
                  'caller': caller or (stack[0] if stack else None), 'budget': hold.get('budget'),
                  'pid': os.getpid(), 'rolled_back': rolled_back, 'ended_at': time.time()}
        with _long_holds_lock:
            _long_holds.append(record)
        if root is not None and held > long_hold_persist_seconds():
            try:
                from .performance_history import append_long_hold
                append_long_hold(root, record)
            except Exception:
                pass  # Durable evidence is best effort; the transaction's outcome stands.
        try:
            sys.stderr.write(f"agentos.storage commit_order_hold held={record['held_seconds']:.3f}s "
                             f"wait={record['wait_seconds']:.3f}s thread={record['thread']!r} "
                             f"rolled_back={rolled_back} stack={' < '.join(record['stack'])}\n")
        except Exception:
            # Evidence must never change or mask the transaction's outcome.
            pass
    bounds = _strict_hold_bounds
    if bounds and held > min(bounds):
        raise StorageError('storage.commit_order_hold_exceeded')


def recent_long_holds():
    """Copies of the recent long commit-order holds in this process, oldest first."""
    with _long_holds_lock:
        return [dict(record) for record in _long_holds]


@contextmanager
def strict_commit_order_holds(seconds):
    """For tests: fail any transaction in this process that holds the lock past ``seconds``.

    The outermost transaction exit raises storage.commit_order_hold_exceeded
    after its commit or rollback. Production code never enters this context;
    there a long hold is only recorded.
    """
    global _strict_hold_bounds
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not seconds > 0:
        raise ValueError('storage.invalid_hold_bound')
    with _long_holds_lock:
        _strict_hold_bounds = _strict_hold_bounds + (seconds,)
    try:
        yield
    finally:
        with _long_holds_lock:
            bounds = list(_strict_hold_bounds)
            bounds.remove(seconds)
            _strict_hold_bounds = tuple(bounds)


# Statement budgets by caller class (corpus/plans/2026-09-16-hard-caps-redesign.md,
# rule 2). ``interactive`` is the default for routes, ticks and projections;
# ``job`` lets planning jobs and Brain turns wait longer for the commit-order lock;
# ``report`` is for snapshot-only harvests. Policy keys hold the numbers.
BUDGETS = ("interactive", "job", "report")
_budget = ContextVar("agentos_database_budget", default=None)


@contextmanager
def budgeted(budget):
    """Make ``budget`` the default class for transactions opened in this context."""
    if not isinstance(budget, str) or budget not in BUDGETS:
        raise ValueError("storage.invalid_budget")
    token = _budget.set(budget)
    try:
        yield
    finally:
        _budget.reset(token)


def budget_timeouts(budget=None, statement_timeout_ms=None):
    """Resolve one caller class to ``(budget, statement_ms, lock_ms)``.

    An explicit statement timeout may only tighten its class bound. The lock
    timeout stays strictly below the statement timeout so contention surfaces
    as LockNotAvailable, which callers handle, never as QueryCanceled.
    """
    from agentos import policy

    if budget is None:
        budget = _budget.get() or "interactive"
    if not isinstance(budget, str) or budget not in BUDGETS:
        raise ValueError("storage.invalid_budget")
    bound = policy.get_int(f"database.budget.{budget}_statement_ms")
    if statement_timeout_ms is None:
        statement_timeout_ms = bound
    if type(statement_timeout_ms) is not int or not 1 <= statement_timeout_ms <= bound:
        raise ValueError("storage.invalid_statement_timeout")
    lock_timeout_ms = max(1, statement_timeout_ms - 500)
    if budget == "job":
        lock_timeout_ms = min(lock_timeout_ms, policy.get_int("database.budget.job_lock_ms"))
    return budget, statement_timeout_ms, lock_timeout_ms


def validate_pair_page(after, limit, *, error):
    """Bound a page whose continuation key is a pair of nonempty strings."""
    if (type(limit) is not int or not 1 <= limit <= 100
            or after is not None and (not isinstance(after, (tuple, list)) or len(after) != 2
                                     or any(not isinstance(key, str) or not key for key in after))):
        raise ValueError(error)


@dataclass(frozen=True)
class Scope:
    workspace: UUID
    principal: UUID

    def __post_init__(self):
        if not isinstance(self.workspace, UUID) or not isinstance(self.principal, UUID):
            raise ValueError("storage.invalid_scope")


class Database:
    """Trusted service only; scope must come from authenticated identity resolution."""

    def __init__(self, dsn: str, *, max_connections: int = 10, newer_schema: bool = False):
        from psycopg.rows import dict_row
        from .metrics_cursor import MeasuredPool, configure
        from .query_metrics import QueryMetrics
        from .integrity_background import Observations
        from .scoreboard_report import ScoreboardObservations
        from .usage_observation import UsageObservations
        from .work_observation import WorkObservations

        if not 1 <= max_connections <= 100:
            raise ValueError("storage.invalid_pool_size")
        self.cache_identity = uuid4().hex
        self.query_metrics = QueryMetrics()
        self.integrity_observations = Observations()
        self.usage_observations = UsageObservations()
        self.scoreboard_observations = ScoreboardObservations()
        self.work_observations = WorkObservations()
        self.performance = None
        # Set by the runtime that knows the state root; long holds then persist there.
        self.long_hold_root = None
        self._performance_lock = Lock()
        self._performance_closed = False
        self._transactions = local()
        self.pool = MeasuredPool(dsn, metrics=self.query_metrics, min_size=0, max_size=max_connections,
                                   connection_class=_tracking_connection_class(), timeout=5, open=True, configure=partial(configure, metrics=self.query_metrics), kwargs={
                                       "row_factory": dict_row, "connect_timeout": 5,
                                       "options": "-c search_path=agentos,pg_catalog",
                                   })
        try:
            with self.pool.connection() as conn:
                row = conn.execute("SELECT rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user").fetchone()
                if conn.info.server_version < 180000 or row["rolsuper"] or row["rolbypassrls"]:
                    raise StorageError("storage.unsafe_runtime_role")
                owner = conn.execute(
                    "SELECT pg_has_role(current_user,nspowner,'MEMBER') AS owns "
                    "FROM pg_namespace WHERE nspname='agentos'").fetchone()
                if owner is None or owner["owns"]:
                    raise StorageError("storage.unsafe_runtime_role")
                # Use resolved connection metadata, including libpq defaults
                # and service files. Credentials never enter the identity.
                self.target_identity = hashlib.sha256(json.dumps((
                    conn.info.host, conn.info.port, conn.info.dbname, conn.info.user)).encode()).hexdigest()[:24]
                from .schema import expected_versions
                versions = conn.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall()
                recorded, expected = [(row["version"], row["digest"]) for row in versions], expected_versions()
                # Only the deploy driver's state reads pass newer_schema: an
                # older driver must still read a database its candidate
                # already migrated. Every other caller keeps the exact match.
                if (recorded[:len(expected)] if newer_schema else recorded) != expected:
                    raise StorageError("storage.schema_version_mismatch")
        except BaseException:
            self.pool.close()
            raise

    def close(self):
        with self._performance_lock:
            self._performance_closed = True
            collector = self.performance
        if collector is not None:
            collector.close()
        self.integrity_observations.close()
        self.usage_observations.close()
        self.scoreboard_observations.close()
        self.work_observations.close()
        self.pool.close()

    @property
    def transaction_active(self):
        return getattr(self._transactions, 'current', None) is not None

    @contextmanager
    def read_snapshot(self, scope, *, project=None):
        """A domain-read snapshot; nested command reads keep their existing commit.

        ``project`` checks reader access to it in the opening statement; see
        ``transaction``.
        """
        nested = self.transaction_active
        with self.transaction(scope, snapshot=not nested, project=project) as conn:
            prior = getattr(conn, '_agentos_read_snapshot', False)
            conn._agentos_read_snapshot = prior or not nested
            try:
                yield conn
            finally:
                conn._agentos_read_snapshot = prior

    def resolve_verified_identity(self, workspace: UUID, *, provider: str, subject: str):
        """Resolve an already-authenticated transport subject, never an email guess.

        The calling server must verify the browser session or bearer token
        first. Missing bindings require explicit account linking. This is not
        itself an authentication API or a way to grant project memberships.
        """
        if not isinstance(workspace, UUID) or not isinstance(provider, str) or not provider or not isinstance(subject, str) or not subject:
            raise ValueError("storage.invalid_verified_identity")
        with self.pool.connection() as conn:
            row = conn.execute("SELECT agentos.resolve_verified_identity(%s,%s,%s) AS id",
                               (workspace, provider, subject)).fetchone()
            if row["id"] is None:
                raise StorageError("storage.identity_link_required")
            return Scope(workspace, row["id"])

    @contextmanager
    def transaction(self, scope: Scope, *, snapshot=False, pool_timeout=None, statement_timeout_ms=None, budget=None,
                    project=None):
        """One pooled transaction bound to ``scope``; a nested call joins the open one.

        With ``project``, the outermost transaction's opening statement checks
        reader access to that project instead of the principal alone and
        remembers it, so a following ``require_project`` read check costs no
        statement. A nested call ignores ``project``: its caller checks.
        """
        from .read_budget import remaining
        seconds = remaining()
        explicit = budget is not None or statement_timeout_ms is not None
        requested_budget = budget
        budget, statement_timeout_ms, lock_timeout_ms = budget_timeouts(budget, statement_timeout_ms)
        current = getattr(self._transactions, 'current', None)
        if current is not None:
            conn, bound, repeatable, timeout = current
            if scope != bound:
                raise StorageError('storage.nested_scope_mismatch')
            if snapshot and not repeatable:
                raise StorageError('storage.nested_snapshot_unavailable')
            # A nested call with no stated budget shares the outer one; an
            # explicit tighter budget cannot be honored inside a wider commit.
            if explicit and statement_timeout_ms < timeout:
                raise StorageError('storage.nested_timeout_unavailable')
            if requested_budget is not None and statement_timeout_ms > timeout:
                raise StorageError('storage.nested_budget_unavailable')
            if budget == 'report' and not getattr(conn, '_agentos_read_snapshot', False):
                raise StorageError('storage.report_requires_read_snapshot')
            # Public graph/domain calls inside one action share its commit.
            # A nested failure rolls back to a savepoint; identity never changes.
            with conn.transaction():
                yield conn
            return
        if budget == 'report' and not snapshot:
            raise ValueError('storage.report_budget_snapshot_required')
        pool_timeout = min(pool_timeout, statement_timeout_ms / 1000) if pool_timeout is not None else statement_timeout_ms / 1000
        if seconds is not None:
            pool_timeout = min(seconds, pool_timeout)
        # The connection ends the hold at commit or rollback, before it
        # returns to the pool; the measure then reports it. A disk-full
        # failure is named only after that rollback.
        measure = _HoldMeasure(self.long_hold_root)
        with _disk_full_named(), measure, self.pool.connection(timeout=pool_timeout) as conn, conn.transaction():
            if snapshot:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            seconds = remaining()
            if seconds is not None:
                # PG18 cancels the entire read transaction at the remaining
                # deadline, including cumulative short statements and waits.
                # LOCAL settings disappear on commit/rollback. HTTP requests
                # do not install a deadline; explicit callers must supply one.
                budget_ms = max(1, int(seconds * 1000))
                conn.execute("SELECT set_config('transaction_timeout',%s,true)", (f'{budget_ms}ms',))
                statement_timeout_ms = min(statement_timeout_ms, budget_ms)
                lock_timeout_ms = min(lock_timeout_ms, max(1, statement_timeout_ms - 500))
            # Every writer takes the workspace commit-order lock first, so a
            # wait on it is expected serialization: let it use most of the
            # statement budget (a flat 3 s cap turned busy ticks into errors,
            # journal_heads 2026-09-13). budget_timeouts keeps the lock
            # timeout strictly below the statement timeout.
            # One round trip binds identity and budget, then checks the
            # principal: three statements per transaction were 60% of all
            # live statements (2026-10-08). OFFSET 0 keeps the subquery a
            # separate plan node, so every set_config runs before
            # require_access reads the identity, and a lock wait inside the
            # check already uses the bound lock_timeout.
            # A known project's reader check is the same function with the
            # project named: the principal check plus the membership check,
            # both share-locked until commit (2026-11-25: the separate check
            # was 161 M of 317 M access statements).
            check = "NULL" if project is None else "%s::uuid"
            conn.execute(f"SELECT agentos.require_access({check},false) FROM (SELECT "
                         "set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true),"
                         "set_config('application_name',%s,true),set_config('statement_timeout',%s,true),"
                         "set_config('lock_timeout',%s,true) OFFSET 0) bound",
                         ((() if project is None else (str(project),)) +
                          (str(scope.workspace), str(scope.principal),
                           f"agentos:{budget}:{_safe_thread_name(current_thread().name)[:40]}",
                           f'{statement_timeout_ms}ms', f'{lock_timeout_ms}ms')))
            self._transactions.current = (conn, scope, snapshot, statement_timeout_ms)
            prior_read_only = getattr(conn, '_agentos_read_snapshot', False)
            conn._agentos_read_snapshot = prior_read_only or budget == 'report'
            conn._agentos_checked = {}
            if project is not None:
                _remember(conn, ('access', project, False))
            conn._agentos_commit_order_hold = None
            conn._agentos_budget = budget
            try:
                yield conn
            finally:
                measure.hold = conn._agentos_commit_order_hold
                conn._agentos_checked = None
                conn._agentos_read_snapshot = prior_read_only
                self._transactions.current = None


def require_project(conn, scope: Scope, project: UUID, *, write=False):
    if write and getattr(conn, '_agentos_read_snapshot', False):
        raise StorageError('storage.read_snapshot_write_forbidden')
    _require_access(conn, project, write)
    if write and not _held(conn, ('commit-order', scope.workspace)):
        if _held(conn, ('job-renewal', scope.workspace)):
            # An observation may already hold its row lock; taking the
            # commit-order lock after it would invert the order below.
            raise StorageError('storage.observation_before_commit_order')
        # Every domain takes the commit-order lock before its row locks. Mixing
        # the reverse order with graph writes would deadlock across domains.
        with _commit_order_wait(), _commit_order_lock_budget(conn):
            waited_from = time.monotonic()
            cursor = conn.execute("SELECT position FROM journal_heads WHERE workspace_id=%s FOR UPDATE",
                                  (scope.workspace,))
            acquired = time.monotonic()
            if cursor.rowcount > 0:
                # The row is locked once the statement returns it. Record
                # before the fetch and before the budget exit restores the
                # timeouts: either can fail while the lock is already held.
                _note_commit_order_hold(conn, waited_from, acquired)
            head = cursor.fetchone()
        if head is None:
            raise StorageError("storage.workspace_unavailable")
        _remember(conn, ('commit-order', scope.workspace))


def require_job_renewal(conn, scope: Scope, project: UUID):
    """Authorize a journal-free update of one latest-state row.

    Two callers use it: JobStore.renew's lease update and the queue groomer's
    unchanged heartbeat (queue_groom.record). It keeps the bound principal, the project writer check
    and the read-snapshot refusal of require_project. It skips only the
    commit-order lock: the caller then locks only the observed row, so it
    never holds a row while waiting for that lock. The same transaction
    cannot take the commit-order lock afterwards. A nested transaction, or
    one already holding the commit-order lock, keeps the established order.
    """
    if getattr(conn, '_num_transactions', None) != 1 or _held(conn, ('commit-order', scope.workspace)):
        require_project(conn, scope, project, write=True)
        return
    if getattr(conn, '_agentos_read_snapshot', False):
        raise StorageError('storage.read_snapshot_write_forbidden')
    _require_access(conn, project, True)
    _remember(conn, ('job-renewal', scope.workspace))


def _require_access(conn, project, write):
    """The access check, once per project and mode in one outermost transaction.

    require_access holds share locks on the principal and membership rows
    until commit, so a revocation waits for this transaction and the next
    transaction checks again. A repeat inside the same transaction sees the
    same locked rows and can only pass, so it is skipped. A check made inside
    a savepoint is not remembered: rolling the savepoint back releases its
    row locks.
    """
    if _held(conn, ('access', project, True)) or not write and _held(conn, ('access', project, False)):
        return
    conn.execute("SELECT agentos.require_access(%s,%s)", (project, write))
    _remember(conn, ('access', project, bool(write)))


def _held(conn, key):
    checked = getattr(conn, '_agentos_checked', None)
    return isinstance(checked, dict) and key in checked


def _remember(conn, key):
    # Only Database.transaction opens a memo, and only a lock taken outside
    # every savepoint lasts until commit. psycopg counts open transaction
    # blocks; when it cannot say, nothing is remembered and every call checks.
    checked = getattr(conn, '_agentos_checked', None)
    if isinstance(checked, dict) and getattr(conn, '_num_transactions', None) == 1:
        checked[key] = True


@contextmanager
def _commit_order_lock_budget(conn):
    """Widen only the wait for the commit-order row to the policy bound.

    A writer that merely queues behind another writer is expected
    serialization, not a fault; the class lock timeout (4.5 s interactive)
    turned those queues into failed requests, planning turns and gates.
    The widened timeouts are restored before the caller's own statements,
    so everything after the lock keeps its class budget. A transaction
    deadline (transaction_timeout) still caps the whole wait.
    """
    from agentos import policy
    from psycopg.errors import LockNotAvailable, QueryCanceled, TransactionTimeout
    row = conn.execute(
        "SELECT current_setting('lock_timeout') AS lock_timeout, "
        "current_setting('statement_timeout') AS statement_timeout").fetchone()
    current_lock_ms = _interval_ms(row["lock_timeout"])
    wait_ms = policy.get_int("database.budget.commit_order_lock_ms")
    if current_lock_ms is None or wait_ms <= current_lock_ms:
        yield
        return
    conn.execute("SELECT set_config('lock_timeout',%s,true),set_config('statement_timeout',%s,true)",
                 (f"{wait_ms}ms", f"{wait_ms + 500}ms"))
    try:
        yield
    except (LockNotAvailable, QueryCanceled, TransactionTimeout):
        # The transaction is aborted; the LOCAL settings die with it.
        raise
    conn.execute("SELECT set_config('lock_timeout',%s,true),set_config('statement_timeout',%s,true)",
                 (row["lock_timeout"], row["statement_timeout"]))


def _interval_ms(text):
    """Postgres renders a millisecond setting as '4500ms', '5s', '1min', or '0'."""
    units = {"ms": 1, "s": 1000, "min": 60000, "h": 3600000, "d": 86400000}
    text = str(text or "").strip()
    for suffix, factor in sorted(units.items(), key=lambda item: -len(item[0])):
        if text.endswith(suffix) and text[:-len(suffix)].isdigit():
            return int(text[:-len(suffix)]) * factor
    return int(text) if text.isdigit() else None


@contextmanager
def _commit_order_wait():
    """Mark a timed-out wait for the commit-order lock; the error still propagates."""
    from psycopg.errors import LockNotAvailable, QueryCanceled, TransactionTimeout
    try:
        yield
    except (LockNotAvailable, QueryCanceled, TransactionTimeout) as exc:
        exc.agentos_commit_order_busy = True
        raise


def commit_order_busy(exc):
    """True only for a timeout while waiting for the workspace commit-order lock."""
    return getattr(exc, "agentos_commit_order_busy", False) is True


@contextmanager
def skip_when_busy():
    """For background ticks only: a busy commit-order lock means try next tick.

    Every other error propagates. Request and command paths must not use this;
    they report contention to their caller.
    """
    try:
        yield
    except Exception as exc:
        if not commit_order_busy(exc):
            raise


@contextmanager
def writer_snapshot(database, scope, project):
    """Check for background work without the commit-order lock.

    The snapshot refuses a reader exactly as a writer would, by the access
    check alone. A caller that finds work opens its own writer transaction.
    """
    with database.read_snapshot(scope) as conn:
        # The writer check implies the reader check; one statement does both.
        _require_access(conn, project, True)
        yield conn


@contextmanager
def project_snapshot(database, scope, project):
    """``read_snapshot`` already checked for reading ``project``.

    A new native transaction checks the project in its opening statement:
    one statement instead of two per project read. Any other database, or a
    read nested in an open transaction, makes the ordinary check.
    """
    if isinstance(database, Database) and not database.transaction_active:
        with database.read_snapshot(scope, project=project) as conn:
            require_project(conn, scope, project)
            yield conn
        return
    with database.read_snapshot(scope) as conn:
        require_project(conn, scope, project)
        yield conn


# A heartbeat advancing the head between snapshot creation and the writer
# lock is transient. Retry it with exponential backoff before refusing.
FENCE_RETRY_ATTEMPTS = 5
FENCE_RETRY_BASE_SECONDS = 0.2


class FencedDatabase:
    """Bind existing pooled transactions to a worker's live domain claim."""

    def __init__(self, database, scope, project, *, identity, validate, scope_error, read_only_validation=False,
                 sleep=None):
        self.database, self.scope, self.project = database, scope, project
        self.validate, self.scope_error = validate, scope_error
        self.read_only_validation = read_only_validation
        self.sleep = time.sleep if sleep is None else sleep
        self.cache_identity = (database.cache_identity, identity)

    @property
    def transaction_active(self):
        return self.database.transaction_active

    @property
    def integrity_observations(self):
        return self.database.integrity_observations

    @property
    def usage_observations(self):
        return self.database.usage_observations

    @property
    def work_observations(self):
        return self.database.work_observations

    @contextmanager
    def read_snapshot(self, scope):
        """Read without holding the workspace writer lock across materialization.

        Domain writes are refused inside this trusted read-only callback.
        The worker claim is checked again in a fresh transaction before any
        result is returned, so a snapshot cannot conceal lease loss.
        """
        if scope != self.scope:
            raise StorageError(self.scope_error)
        if not self.read_only_validation:
            # Command validators may themselves require the writer lock. Keep
            # their original atomic fence; only audited read validators opt in.
            with self.transaction(scope, snapshot=not self.transaction_active) as conn:
                yield conn
            return
        if self.transaction_active:
            with self.transaction(scope) as conn:
                yield conn
            return
        with self.database.read_snapshot(scope) as conn:
            require_project(conn, scope, self.project)
            self.validate(conn)
            yield conn
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, self.project)
            self.validate(conn)

    @contextmanager
    def transaction(self, scope, *, snapshot=False, pool_timeout=None, statement_timeout_ms=None, budget=None):
        from psycopg.errors import SerializationFailure

        if scope != self.scope:
            raise StorageError(self.scope_error)
        for attempt in range(FENCE_RETRY_ATTEMPTS):
            if attempt:
                self.sleep(FENCE_RETRY_BASE_SECONDS * 2 ** (attempt - 1))
            entered = False
            try:
                with self.database.transaction(scope, snapshot=snapshot, pool_timeout=pool_timeout,
                                               statement_timeout_ms=statement_timeout_ms, budget=budget) as conn:
                    require_project(conn, scope, self.project,
                                    write=not getattr(conn, '_agentos_read_snapshot', False))
                    self.validate(conn)
                    entered = True
                    yield conn
                    self.validate(conn)
                return
            except SerializationFailure as exc:
                # A heartbeat can advance the head between snapshot creation
                # and its writer lock. Retry only before any caller code ran;
                # never replay a body or external action after yielding.
                if entered:
                    raise
                if attempt == FENCE_RETRY_ATTEMPTS - 1:
                    raise StorageError('storage.fenced_snapshot_changed') from exc
