"""Caller budgets and read-only report behavior on actual PostgreSQL."""

from contextlib import contextmanager
from pathlib import Path
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from tests.native_case import NativeCase
from agentos.storage.database import budgeted as caller_budget
from agentos.storage.database import StorageError, require_project


class DatabaseBudgetTests(NativeCase):
    def test_invalid_budget_classes_fail_with_a_named_error(self):
        for value in ('unknown', [], 1):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'storage.invalid_budget'):
                with caller_budget(value):
                    self.fail('Invalid budget accepted')

    def test_default_and_caller_classes_set_real_database_deadlines(self):
        expected = {'interactive': ('5s', '4500ms'), 'job': ('30s', '20s'),
                    'report': ('1min', '59500ms')}
        for name, pair in expected.items():
            with self.subTest(name=name), self.database.transaction(self.scope, budget=name, snapshot=name == 'report') as conn:
                actual = (conn.execute('SHOW statement_timeout').fetchone()['statement_timeout'],
                          conn.execute('SHOW lock_timeout').fetchone()['lock_timeout'])
                self.assertEqual(actual, pair)
        with self.assertRaisesRegex(ValueError, 'storage.invalid_statement_timeout'):
            with self.database.transaction(self.scope, statement_timeout_ms=5001):
                self.fail('Interactive caller accepted a job-sized deadline')

    def test_nested_defaults_inherit_without_widening_and_context_resets(self):
        with caller_budget('job'):
            with self.database.transaction(self.scope) as outer:
                with self.database.transaction(self.scope) as inner:
                    self.assertIs(inner, outer)
                    self.assertEqual(inner.execute('SHOW statement_timeout').fetchone()['statement_timeout'], '30s')
        with self.database.transaction(self.scope) as conn:
            self.assertEqual(conn.execute('SHOW statement_timeout').fetchone()['statement_timeout'], '5s')
            with self.assertRaisesRegex(StorageError, 'storage.nested_budget_unavailable'):
                with self.database.transaction(self.scope, budget='job'):
                    self.fail('Nested caller widened its transaction')

    def test_report_refuses_domain_writes_and_leaves_pool_connection_usable(self):
        with caller_budget('report'), self.database.transaction(self.scope, budget='report', snapshot=True) as conn:
            self.assertEqual(conn.execute('SHOW transaction_isolation').fetchone()['transaction_isolation'], 'repeatable read')
            self.assertEqual(list(self.graph.iter_type('Event')), [])
            with self.assertRaisesRegex(StorageError, 'storage.read_snapshot_write_forbidden'):
                require_project(conn, self.scope, self.project, write=True)
        created = self.graph.put_node('Event', {'kind': 'after.report'}, {'creator': 'test'})
        self.assertIsNotNone(self.graph.get(created.id))

    def test_job_waits_through_long_writer_contention_while_snapshot_reads_finish(self):
        held, release = threading.Event(), threading.Event()
        errors = []
        def holder():
            try:
                with self.graph.transaction():
                    held.set()
                    if not release.wait(12):
                        raise AssertionError('Test failed to release its writer')
            except BaseException as error:
                errors.append(error)
        thread = threading.Thread(target=holder)
        thread.start()
        self.addCleanup(lambda: (release.set(), thread.join(15)))
        self.assertTrue(held.wait(5))
        with self.database.read_snapshot(self.scope) as conn:
            self.assertEqual(conn.execute('SELECT 1 AS ok').fetchone()['ok'], 1)
        timer = threading.Timer(8, release.set)
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        with self.database.transaction(self.scope, budget='job') as conn:
            require_project(conn, self.scope, self.project, write=True)
        self.assertGreaterEqual(time.monotonic() - started, 7)
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def _hold_commit_order_lock(self, seconds):
        """Hold the workspace commit-order lock from another thread."""
        held, release = threading.Event(), threading.Event()
        errors = []

        def holder():
            try:
                with self.graph.transaction():
                    held.set()
                    if not release.wait(seconds + 10):
                        raise AssertionError('Test failed to release its writer')
            except BaseException as error:
                errors.append(error)
        thread = threading.Thread(target=holder, name='holder')
        thread.start()
        self.addCleanup(lambda: (release.set(), thread.join(15)))
        self.assertTrue(held.wait(5))
        timer = threading.Timer(seconds, release.set)
        timer.start()
        self.addCleanup(timer.cancel)
        return thread, errors

    def test_interactive_writer_queues_behind_a_long_holder_instead_of_failing(self):
        # Interactive class: 5 s statement / 4.5 s lock. The holder keeps the
        # commit-order row for 7 s; the policy bound (15 s) lets the writer
        # queue instead of failing, and its own budget is restored afterwards.
        thread, errors = self._hold_commit_order_lock(7)
        started = time.monotonic()
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project, write=True)
            waited = time.monotonic() - started
            restored = (conn.execute('SHOW statement_timeout').fetchone()['statement_timeout'],
                        conn.execute('SHOW lock_timeout').fetchone()['lock_timeout'])
            self.assertEqual(conn.execute('SHOW application_name').fetchone()['application_name'],
                             f'agentos:interactive:{threading.current_thread().name[:40]}')
        self.assertGreaterEqual(waited, 6)
        self.assertEqual(restored, ('5s', '4500ms'))
        thread.join(5)
        self.assertEqual(errors, [])

    def test_commit_order_wait_still_fails_past_the_policy_bound(self):
        # Bound widened to 6 s; the holder keeps the row for 9 s, so the
        # writer waits past its 4.5 s class timeout but still fails at the
        # bound as a commit-order-busy error, never an unbounded wait.
        with mock.patch('agentos.policy.get_int', side_effect=lambda key: {
                'database.budget.commit_order_lock_ms': 6000,
                'database.budget.interactive_statement_ms': 5000,
                'database.budget.job_statement_ms': 30000,
                'database.budget.job_lock_ms': 20000,
                'database.budget.report_statement_ms': 60000}[key]):
            thread, errors = self._hold_commit_order_lock(9)
            from agentos.storage.database import commit_order_busy
            started = time.monotonic()
            with self.assertRaises(Exception) as caught:
                with self.database.transaction(self.scope) as conn:
                    require_project(conn, self.scope, self.project, write=True)
            waited = time.monotonic() - started
            self.assertTrue(commit_order_busy(caught.exception), caught.exception)
            self.assertGreaterEqual(waited, 5.5)
            self.assertLess(waited, 8.5)
        thread.join(12)
        self.assertEqual(errors, [])

    def test_interval_rendering_parses_every_postgres_unit(self):
        from agentos.storage.database import _interval_ms
        self.assertEqual([_interval_ms(v) for v in ('4500ms', '5s', '1min', '0', '2h', 'x')],
                         [4500, 5000, 60000, 0, 7200000, None])


class FencedSnapshotContentionTests(NativeCase):
    def fenced(self, validate=lambda conn: None):
        from agentos.storage.database import FencedDatabase
        return FencedDatabase(self.database, self.scope, self.project,
            identity='disposable contention proof', validate=validate,
            scope_error='fixture.scope_changed', sleep=lambda seconds: None)

    def collide(self, count, callback):
        """Advance the real journal after each selected snapshot was opened."""
        from agentos.storage import database
        observer = threading.get_ident()
        collisions = []
        with ThreadPoolExecutor(max_workers=1) as pool:
            def checked(conn, scope, project, **options):
                if (threading.get_ident() == observer and options.get('write')
                        and len(collisions) < count):
                    collisions.append(pool.submit(self.graph.put_node, 'Event',
                        {'kind': 'fixture.concurrent_writer', 'attempt': len(collisions)},
                        {'creator': 'fixture'}).result(timeout=5))
                return require_project(conn, scope, project, **options)
            with mock.patch.object(database, 'require_project', side_effect=checked):
                callback()
        self.assertEqual(len(collisions), count)

    def test_every_attempt_colliding_before_entry_refuses_with_typed_error_without_running_body(self):
        from agentos.storage.database import FENCE_RETRY_ATTEMPTS
        def read():
            with self.assertRaisesRegex(StorageError, 'storage.fenced_snapshot_changed'):
                with self.fenced().read_snapshot(self.scope):
                    self.fail('A conflicted snapshot ran its caller')
        self.collide(FENCE_RETRY_ATTEMPTS, read)

    def test_all_but_the_last_attempt_colliding_before_entry_still_runs_body_once(self):
        from agentos.storage.database import FENCE_RETRY_ATTEMPTS
        calls = []
        def read():
            with self.fenced().read_snapshot(self.scope) as conn:
                calls.append(conn.execute('SELECT 1 AS ok').fetchone()['ok'])
        self.collide(FENCE_RETRY_ATTEMPTS - 1, read)
        self.assertEqual(calls, [1])

    def test_conflict_after_caller_entry_is_never_replayed_or_reclassified(self):
        from psycopg.errors import SerializationFailure
        from agentos.storage.graph import GraphStore
        for where in ('body', 'final_validation'):
            with self.subTest(where=where):
                calls, validations = [], []
                error = SerializationFailure('fixture conflict after caller entry')
                def validate(conn):
                    validations.append(conn)
                    if where == 'final_validation' and len(validations) == 2:
                        raise error
                database = self.fenced(validate)
                with self.assertRaises(SerializationFailure) as refused:
                    with database.transaction(self.scope) as conn:
                        tx = GraphStore(conn, self.scope, self.project, project_only=True)
                        calls.append(tx.put_node('Event', {'kind': 'fixture.rolled_back'},
                                                {'creator': 'fixture'}).id)
                        if where == 'body':
                            raise error
                self.assertIs(refused.exception, error)
                self.assertEqual(len(calls), 1)
                self.assertIsNone(self.graph.get(calls[0]))


@contextmanager
def recorded_statements():
    """Record the SQL text of every statement the runtime pool executes."""
    from agentos.storage.metrics_cursor import MeasuredCursor
    seen = []
    original = MeasuredCursor._execute_measured

    def record(cursor, method, query, *args, **kwargs):
        seen.append(query if isinstance(query, str) else repr(query))
        return original(cursor, method, query, *args, **kwargs)
    with mock.patch.object(MeasuredCursor, '_execute_measured', record):
        yield seen


def count(statements, fragment):
    return sum(fragment in text for text in statements)


class OncePerTransactionTests(NativeCase):
    """The per-transaction bind and access checks run once (2026-10-08 sweep)."""

    PROJECT_CHECK = 'agentos.require_access(%s,%s)'
    COMMIT_ORDER = 'SELECT position FROM journal_heads WHERE workspace_id=%s FOR UPDATE'

    def test_one_statement_binds_identity_budget_and_checks_the_principal(self):
        with recorded_statements() as seen, self.database.transaction(self.scope) as conn:
            bound = conn.execute(
                "SELECT current_setting('agentos.workspace_id') AS workspace, "
                "current_setting('agentos.principal_id') AS principal, "
                "current_setting('application_name') AS application, "
                "current_setting('statement_timeout') AS statement, "
                "current_setting('lock_timeout') AS lock").fetchone()
        self.assertEqual(len(seen), 2, seen)
        self.assertIn('require_access(NULL,false)', seen[0])
        self.assertIn("set_config('agentos.principal_id'", seen[0])
        self.assertEqual(bound, {'workspace': str(self.scope.workspace), 'principal': str(self.scope.principal),
                                 'application': f'agentos:interactive:{threading.current_thread().name[:40]}',
                                 'statement': '5s', 'lock': '4500ms'})

    def test_application_name_never_carries_a_token_from_the_thread_name(self):
        tokens = ('a3f9c2e1b7d04f6a9e8c1b2d3e4f5a6b', 'kJ3_x-Qp9LmN2vB7wXyZ', 'kJx-QpLmNvBwXyZ_aBcDeFg')
        for token in tokens:
            with self.subTest(token=token):
                seen, errors = [], []

                def open_transaction():
                    try:
                        with self.database.transaction(self.scope) as conn:
                            seen.append(conn.execute(
                                'SELECT application_name FROM pg_stat_activity '
                                'WHERE pid = pg_backend_pid()').fetchone()['application_name'])
                    except BaseException as error:
                        errors.append(error)
                worker = threading.Thread(target=open_transaction, name=f'planning-lease-{token}')
                worker.start()
                worker.join(10)
                self.assertFalse(worker.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(seen, ['agentos:interactive:planning-<id>'])
                for part in (token, token[:8], token[-8:]):
                    self.assertNotIn(part, seen[0])

    def test_writes_in_one_transaction_check_access_and_lock_commit_order_once(self):
        with recorded_statements() as seen, self.graph.transaction() as tx:
            for index in range(3):
                tx.put_node('Event', {'kind': 'fixture.once', 'index': index}, {'creator': 'test'})
            with self.graph.transaction() as nested:
                nested.put_node('Event', {'kind': 'fixture.nested'}, {'creator': 'test'})
            require_project(tx.conn, self.scope, self.project)
        # Before the sweep: six project checks and five commit-order locks.
        self.assertEqual(count(seen, self.PROJECT_CHECK), 1, seen)
        self.assertEqual(count(seen, self.COMMIT_ORDER), 1, seen)
        self.assertEqual(len(list(self.graph.iter_type('Event'))), 4)

    def test_a_planning_attempt_reads_impact_dossiers_without_the_commit_order_lock(self):
        from agentos.storage.database import FencedDatabase
        from agentos.storage.project_graph import ProjectGraph
        fenced = FencedDatabase(self.database, self.scope, self.project, identity=('fixture',),
                                validate=lambda conn: None, scope_error='storage.fixture_mismatch',
                                read_only_validation=True)
        graph = ProjectGraph(fenced, self.scope, self.project)
        with recorded_statements() as seen:
            self.assertEqual(graph.impact_dossier_nodes('fixture-repository'), [])
        self.assertEqual(count(seen, self.COMMIT_ORDER), 0, seen)

    def test_every_transaction_checks_again_after_a_revocation(self):
        with self.graph.transaction() as tx:
            tx.put_node('Event', {'kind': 'fixture.before_revocation'}, {'creator': 'test'})
        self.identities.remove_membership(self.scope.workspace, self.project, self.scope.principal)
        with self.assertRaisesRegex(Exception, 'storage.project_forbidden'):
            with self.graph.transaction():
                self.fail('A removed membership was accepted')
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.private, write=True)
        self.identities.revoke(self.scope.workspace, self.scope.principal)
        with self.assertRaisesRegex(Exception, 'storage.principal_unavailable'):
            with self.database.transaction(self.scope):
                self.fail('A revoked principal opened a transaction')

    def test_a_revocation_waits_for_the_transaction_that_skipped_its_repeat_check(self):
        finished, errors = threading.Event(), []

        def revoke():
            try:
                self.identities.revoke(self.scope.workspace, self.scope.principal)
            except BaseException as error:
                errors.append(error)
            finished.set()
        revoker = threading.Thread(target=revoke)
        with self.graph.transaction() as tx:
            revoker.start()
            self.addCleanup(revoker.join, 10)
            # The remembered check still holds its share lock on the principal.
            self.assertFalse(finished.wait(1.0))
            with recorded_statements() as seen:
                require_project(tx.conn, self.scope, self.project, write=True)
            self.assertEqual(seen, [])
        self.assertTrue(finished.wait(10))
        self.assertEqual(errors, [])
        with self.assertRaisesRegex(Exception, 'storage.principal_unavailable'):
            with self.database.transaction(self.scope):
                self.fail('A revoked principal opened a transaction')

    def test_reader_check_never_satisfies_a_writer_check(self):
        from agentos.storage.database import Scope, writer_snapshot
        reader = Scope(self.scope.workspace, self.reader)
        with self.assertRaisesRegex(Exception, 'storage.project_forbidden'):
            with self.database.transaction(reader) as conn:
                require_project(conn, reader, self.project)
                require_project(conn, reader, self.project, write=True)
        with recorded_statements() as seen, self.assertRaisesRegex(Exception, 'storage.project_forbidden'):
            with writer_snapshot(self.database, reader, self.project):
                self.fail('A reader passed the writer snapshot')
        # One bind statement and one writer check; before, a reader check too.
        self.assertEqual(count(seen, 'require_access('), 2, seen)

    def test_a_project_read_checks_its_project_in_the_opening_statement(self):
        from agentos.storage.database import project_snapshot
        node = self.graph.put_node('Event', {'kind': 'fixture.project_read'}, {'creator': 'test'})
        with recorded_statements() as seen:
            self.assertEqual(self.graph.get(node.id), node)
        # 2026-11-25: a bind with the principal check, then a project check.
        self.assertEqual(count(seen, 'require_access('), 1, seen)
        bind, = [text for text in seen if 'require_access(' in text]
        self.assertIn('require_access(%s::uuid,false)', bind)
        self.assertIn("set_config('agentos.principal_id'", bind)
        with recorded_statements() as seen, project_snapshot(self.database, self.scope, self.project) as conn:
            require_project(conn, self.scope, self.project)
            require_project(conn, self.scope, self.project)
        # A repeated read check in the same transaction runs no statement.
        self.assertEqual(count(seen, 'require_access('), 1, seen)
        with recorded_statements() as seen:
            self.graph.get(node.id)
        # The next transaction checks again.
        self.assertEqual(count(seen, 'require_access('), 1, seen)

    def test_the_opening_project_check_refuses_like_the_separate_one(self):
        from agentos.storage.database import Scope, project_snapshot
        reader = Scope(self.scope.workspace, self.reader)
        with self.assertRaisesRegex(Exception, 'storage.project_forbidden'):
            with project_snapshot(self.database, reader, self.private):
                self.fail('A non-member read a private project')
        with self.assertRaisesRegex(Exception, 'storage.project_forbidden'):
            self.reader_graph(self.private).get('missing')
        # A reader check remembered at the start never satisfies a writer check.
        with recorded_statements() as seen, self.assertRaisesRegex(Exception, 'storage.project_forbidden'):
            with self.database.transaction(reader, project=self.project) as conn:
                require_project(conn, reader, self.project)
                require_project(conn, reader, self.project, write=True)
        self.assertEqual(count(seen, 'require_access('), 2, seen)
        self.identities.remove_membership(self.scope.workspace, self.project, self.reader)
        with self.assertRaisesRegex(Exception, 'storage.project_forbidden'):
            self.reader_graph().get('missing')
        self.identities.revoke(self.scope.workspace, self.scope.principal)
        with self.assertRaisesRegex(Exception, 'storage.principal_unavailable'):
            self.graph.get('missing')

    def test_a_check_inside_a_rolled_back_savepoint_is_made_again(self):
        with self.database.transaction(self.scope) as conn:
            with recorded_statements() as seen:
                try:
                    with self.database.transaction(self.scope) as nested:
                        require_project(nested, self.scope, self.project, write=True)
                        raise RuntimeError('fixture rollback')
                except RuntimeError:
                    pass
                # The rollback released the savepoint's row locks.
                require_project(conn, self.scope, self.project, write=True)
                require_project(conn, self.scope, self.project, write=True)
        self.assertEqual(count(seen, self.PROJECT_CHECK), 2, seen)
        self.assertEqual(count(seen, self.COMMIT_ORDER), 2, seen)


class FakeClock:
    """A monotonic clock the test moves by hand; wall time stays real."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return time.time()

    def advance(self, seconds):
        self.now += seconds


class BrokenStream:
    def write(self, text):
        raise BrokenPipeError('fixture stderr closed')

    def flush(self):
        raise BrokenPipeError('fixture stderr closed')


class CommitOrderHoldEvidenceTests(NativeCase):
    """A long hold of the commit-order lock names the code path that held it.

    The database and its locks are real. Durations come from a controlled
    clock, so the boundaries do not depend on how loaded the host is.
    """

    SECRET = 'fixture-bound-parameter-7f3a'

    def setUp(self):
        super().setUp()
        from agentos.storage import database
        self.started = time.time()
        self.clock = FakeClock()
        patch = mock.patch.object(database, 'time', self.clock)
        patch.start()
        self.addCleanup(patch.stop)

    def new_holds(self):
        from agentos.storage.database import recent_long_holds
        return [hold for hold in recent_long_holds() if hold['ended_at'] >= self.started]

    @contextmanager
    def captured_stderr(self, stream=None):
        import io
        with mock.patch('sys.stderr', stream if stream is not None else io.StringIO()) as patched:
            yield patched

    def _write_and_hold(self, seconds, *, fail=False):
        with self.graph.transaction() as tx:
            tx.put_node('Event', {'kind': 'fixture.hold', 'value': self.SECRET}, {'creator': 'test'})
            self.clock.advance(seconds)
            if fail:
                raise RuntimeError('fixture rollback')

    def _locked_savepoint_rolled_back(self, seconds):
        try:
            with self.database.transaction(self.scope) as savepoint:
                require_project(savepoint, self.scope, self.project, write=True)
                self.clock.advance(seconds)
                raise RuntimeError('fixture savepoint rollback')
        except RuntimeError:
            pass

    def test_production_threshold_is_two_seconds(self):
        from agentos.storage import database
        self.assertEqual(database.COMMIT_ORDER_HOLD_WARN_SECONDS, 2.0)

    def test_long_hold_records_one_entry_and_one_line_with_the_callers_frame(self):
        with self.captured_stderr() as stderr:
            self._write_and_hold(3.0)
        holds = self.new_holds()
        self.assertEqual(len(holds), 1, holds)
        hold = holds[0]
        self.assertEqual((hold['held_seconds'], hold['wait_seconds'], hold['rolled_back']), (3.0, 0.0, False))
        self.assertEqual(hold['thread'], threading.current_thread().name)
        self.assertLessEqual(len(hold['stack']), 12)
        self.assertTrue(hold['stack'][0].startswith('agentos/storage/project_graph.py:'), hold['stack'])
        self.assertTrue(any(frame.startswith('tests/test_database_budgets.py:')
                            and frame.endswith(':_write_and_hold') for frame in hold['stack']), hold['stack'])
        self.assertTrue(any(frame.endswith(':test_long_hold_records_one_entry_and_one_line_with_the_callers_frame')
                            for frame in hold['stack']), hold['stack'])
        self.assertFalse(any('database.py' in frame or 'contextlib' in frame for frame in hold['stack']))
        lines = stderr.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn('commit_order_hold held=3.000s wait=0.000s', lines[0])
        self.assertIn(f"thread='{threading.current_thread().name}'", lines[0])
        self.assertIn(':_write_and_hold', lines[0])
        self.assertEqual(len(list(self.graph.iter_type('Event'))), 1)

    def test_holds_over_the_interactive_budget_persist_under_the_state_root(self):
        import os
        import tempfile
        from agentos.storage import database
        from agentos.storage.performance_history import read_long_holds
        self.assertEqual(database.long_hold_persist_seconds(), 5.0)
        with tempfile.TemporaryDirectory() as temporary:
            os.chmod(temporary, 0o700)
            self.database.long_hold_root = temporary
            with self.captured_stderr():
                self._write_and_hold(3.0)
                self.assertEqual(read_long_holds(temporary), [])
                self._write_and_hold(6.0)
            rows = read_long_holds(temporary)
            self.assertEqual(len(rows), 1, rows)
            row = rows[0]
            self.assertEqual((row['held_seconds'], row['wait_seconds'], row['rolled_back'], row['pid'],
                              row['budget']), (6.0, 0.0, False, os.getpid(), 'interactive'))
            self.assertEqual(row['thread'], threading.current_thread().name)
            self.assertEqual(row['stack'], list(self.new_holds()[-1]['stack']))
            self.assertTrue(row['caller'].startswith('tests/test_database_budgets.py:'), row)
            self.assertTrue(row['caller'].endswith(':_write_and_hold'), row)
            self.database.long_hold_root = str(Path(temporary) / 'absent' / 'deeper')
            with self.captured_stderr():
                self._write_and_hold(6.0)  # An unwritable root never changes the outcome.
            self.assertEqual(len(self.new_holds()), 3)

    def test_the_hold_ends_at_commit_not_when_the_connection_returns_to_the_pool(self):
        pool = self.database.pool
        original = pool.putconn

        def slow_return(conn):
            self.clock.advance(5.0)
            return original(conn)
        with mock.patch.object(pool, 'putconn', side_effect=slow_return), self.captured_stderr():
            self._write_and_hold(1.0)
            self._write_and_hold(3.0)
        self.assertEqual([hold['held_seconds'] for hold in self.new_holds()], [3.0])

    def test_a_rolled_back_hold_is_measured_too(self):
        with self.captured_stderr() as stderr, self.assertRaisesRegex(RuntimeError, 'fixture rollback'):
            self._write_and_hold(3.0, fail=True)
        self.assertEqual([(hold['held_seconds'], hold['rolled_back']) for hold in self.new_holds()], [(3.0, True)])
        self.assertIn('rolled_back=True', stderr.getvalue())
        self.assertEqual(list(self.graph.iter_type('Event')), [])

    def test_read_only_and_short_write_transactions_record_nothing(self):
        with self.captured_stderr() as stderr:
            with self.database.transaction(self.scope) as conn:
                require_project(conn, self.scope, self.project)
                self.clock.advance(5.0)
            with self.database.read_snapshot(self.scope) as conn:
                require_project(conn, self.scope, self.project)
                self.clock.advance(5.0)
            self._write_and_hold(1.9)
        self.assertEqual(self.new_holds(), [])
        self.assertEqual(stderr.getvalue(), '')

    def test_a_released_savepoint_keeps_the_hold_until_the_outermost_exit(self):
        with self.captured_stderr() as stderr:
            with self.database.transaction(self.scope):
                with self.graph.transaction() as nested:
                    nested.put_node('Event', {'kind': 'fixture.nested'}, {'creator': 'test'})
                self.clock.advance(1.5)
                # The inner exit does not end the hold.
                self.assertEqual(self.new_holds(), [])
                self.clock.advance(1.0)
        self.assertEqual([hold['held_seconds'] for hold in self.new_holds()], [2.5])
        self.assertEqual(len(stderr.getvalue().splitlines()), 1)

    def test_a_savepoint_rollback_ends_the_hold_before_later_unlocked_work(self):
        from agentos.storage.database import strict_commit_order_holds
        other = []
        with self.captured_stderr(), strict_commit_order_holds(1.0):
            with self.database.transaction(self.scope):
                self._locked_savepoint_rolled_back(0.01)
                # The rollback really released the lock: another writer commits now.
                writer = threading.Thread(target=lambda: other.append(self.graph.put_node(
                    'Event', {'kind': 'fixture.other_writer'}, {'creator': 'test'}).id))
                writer.start()
                writer.join(5)
                self.assertFalse(writer.is_alive())
                self.clock.advance(3.0)
        self.assertEqual(len(other), 1)
        self.assertEqual(self.new_holds(), [])

    def test_a_retake_after_a_savepoint_rollback_adds_only_the_held_intervals(self):
        with self.captured_stderr():
            with self.database.transaction(self.scope) as conn:
                self._locked_savepoint_rolled_back(1.0)
                self.clock.advance(5.0)
                require_project(conn, self.scope, self.project, write=True)
                self.clock.advance(1.5)
        holds = self.new_holds()
        self.assertEqual([hold['held_seconds'] for hold in holds], [2.5])
        self.assertTrue(any(frame.endswith(':_locked_savepoint_rolled_back') for frame in holds[0]['stack']))

    def test_strict_bound_raises_for_a_long_hold_and_not_for_a_short_one(self):
        from agentos.storage.database import strict_commit_order_holds
        with self.captured_stderr(), strict_commit_order_holds(1.0):
            self._write_and_hold(0.5)
            with self.assertRaisesRegex(StorageError, 'storage.commit_order_hold_exceeded'):
                self._write_and_hold(1.5)
            # A rolled-back long hold fails too; the original error stays as context.
            with self.assertRaisesRegex(StorageError, 'storage.commit_order_hold_exceeded') as caught:
                self._write_and_hold(1.5, fail=True)
            self.assertIsInstance(caught.exception.__context__, RuntimeError)
        # The bound is checked after commit, so the two committed writes stay.
        self.assertEqual(len(list(self.graph.iter_type('Event'))), 2)
        # Outside the context a long hold is only recorded.
        with self.captured_stderr():
            self._write_and_hold(3.0)
        self.assertEqual(len(list(self.graph.iter_type('Event'))), 3)
        for bad in (0, -1, True, '1', None):
            with self.subTest(bound=bad), self.assertRaisesRegex(ValueError, 'storage.invalid_hold_bound'):
                with strict_commit_order_holds(bad):
                    self.fail('An invalid bound was accepted')

    def test_a_failing_stderr_never_changes_the_transaction_outcome(self):
        with self.captured_stderr(BrokenStream()):
            self._write_and_hold(3.0)
            with self.assertRaisesRegex(RuntimeError, 'fixture rollback') as caught:
                self._write_and_hold(3.0, fail=True)
        self.assertIsNone(caught.exception.__context__)
        self.assertEqual(len(list(self.graph.iter_type('Event'))), 1)
        self.assertEqual([hold['rolled_back'] for hold in self.new_holds()], [False, True])

    @contextmanager
    def failing_timeout_restore(self, held):
        """Fail the statement that restores the class timeouts after the lock is taken."""
        from agentos.storage.metrics_cursor import MeasuredCursor
        original = MeasuredCursor._execute_measured
        widened = []

        def execute(cursor, method, query, *args, **kwargs):
            if isinstance(query, str) and query.startswith("SELECT set_config('lock_timeout'"):
                widened.append(query)
                if len(widened) == 2:
                    self.clock.advance(held)
                    raise RuntimeError('fixture timeout restore failed')
            return original(cursor, method, query, *args, **kwargs)
        # Only the failed restore advances the clock, so a 3 s hold proves it ran.
        with mock.patch.object(MeasuredCursor, '_execute_measured', execute):
            yield

    def _lock_with_failing_restore(self, held):
        with self.failing_timeout_restore(held), self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project, write=True)
            self.fail('A failed timeout restore returned to the caller')

    def test_a_failed_timeout_restore_still_records_the_hold(self):
        from agentos.storage.database import strict_commit_order_holds
        with self.captured_stderr() as stderr:
            with self.assertRaisesRegex(RuntimeError, 'fixture timeout restore failed') as caught:
                self._lock_with_failing_restore(3.0)
        self.assertIsNone(caught.exception.__context__)
        holds = self.new_holds()
        self.assertEqual([(hold['held_seconds'], hold['rolled_back']) for hold in holds], [(3.0, True)])
        self.assertTrue(any(frame.endswith(':_lock_with_failing_restore') for frame in holds[0]['stack']))
        self.assertEqual(len(stderr.getvalue().splitlines()), 1)
        # Strict mode still fails the long hold; the restore error stays in the chain.
        with self.captured_stderr(), strict_commit_order_holds(1.0):
            with self.assertRaisesRegex(StorageError, 'storage.commit_order_hold_exceeded') as strict:
                self._lock_with_failing_restore(3.0)
        self.assertIsInstance(strict.exception.__context__, RuntimeError)
        self.assertEqual(str(strict.exception.__context__), 'fixture timeout restore failed')
        self.assertEqual(len(self.new_holds()), 2)

    @contextmanager
    def failing_commit_order_fetch(self):
        """Fail the first fetch of the commit-order row after its statement ran."""
        from agentos.storage.metrics_cursor import MeasuredCursor
        from agentos.storage.read_budget import ReadBudgetExceeded
        original_execute, original_fetch = MeasuredCursor._execute_measured, MeasuredCursor.fetchone
        failed = []

        def execute(cursor, method, query, *args, **kwargs):
            cursor._fixture_commit_order = (isinstance(query, str) and 'journal_heads' in query
                                            and 'FOR UPDATE' in query)
            return original_execute(cursor, method, query, *args, **kwargs)

        def fetchone(cursor):
            if getattr(cursor, '_fixture_commit_order', False) and not failed:
                failed.append(True)
                raise ReadBudgetExceeded()
            return original_fetch(cursor)
        with mock.patch.object(MeasuredCursor, '_execute_measured', execute), \
                mock.patch.object(MeasuredCursor, 'fetchone', fetchone):
            yield failed

    def _hold_after_failed_fetch(self, seconds):
        from psycopg.errors import LockNotAvailable
        from agentos.storage.read_budget import ReadBudgetExceeded
        with self.failing_commit_order_fetch() as failed, self.database.transaction(self.scope) as conn:
            with self.assertRaises(ReadBudgetExceeded):
                require_project(conn, self.scope, self.project, write=True)
            self.assertEqual(failed, [True])
            # The caller caught the error, and the lock is really still held.
            blocked = []

            def other_writer():
                try:
                    with self.database.transaction(self.scope) as other:
                        other.execute('SELECT position FROM journal_heads WHERE workspace_id=%s '
                                      'FOR UPDATE NOWAIT', (self.scope.workspace,))
                except LockNotAvailable:
                    blocked.append(True)
            writer = threading.Thread(target=other_writer)
            writer.start()
            writer.join(5)
            self.assertEqual(blocked, [True])
            self.clock.advance(seconds)

    def test_a_failed_fetch_after_the_lock_still_records_the_hold(self):
        from agentos.storage.database import strict_commit_order_holds
        with self.captured_stderr() as stderr:
            self._hold_after_failed_fetch(3.0)
        holds = self.new_holds()
        self.assertEqual([(hold['held_seconds'], hold['rolled_back']) for hold in holds], [(3.0, False)])
        self.assertTrue(any(frame.endswith(':_hold_after_failed_fetch') for frame in holds[0]['stack']))
        self.assertEqual(len(stderr.getvalue().splitlines()), 1)
        with self.captured_stderr(), strict_commit_order_holds(1.0):
            with self.assertRaisesRegex(StorageError, 'storage.commit_order_hold_exceeded'):
                self._hold_after_failed_fetch(3.0)
        self.assertEqual(len(self.new_holds()), 2)

    def test_thread_names_lose_tokens_and_identifiers(self):
        from agentos.storage.database import _safe_thread_name
        tokens = ('a3f9c2e1b7d04f6a9e8c1b2d3e4f5a6b', 'kJ3_x-Qp9LmN2vB7wXyZ', 'kJx-QpLmNvBwXyZ_aBcDeFg')
        for token in tokens:
            with self.subTest(token=token):
                name = f'planning-lease-{token}'
                writer = threading.Thread(target=self._write_and_hold, args=(3.0,), name=name)
                with self.captured_stderr() as stderr:
                    writer.start()
                    writer.join(10)
                self.assertFalse(writer.is_alive())
                record = self.new_holds()[-1]
                evidence = stderr.getvalue() + repr(record)
                self.assertTrue(record['thread'].startswith('planning-'), record['thread'])
                for part in (token, token[:8], token[-8:]):
                    self.assertNotIn(part, evidence)
        # Plain words stay, including real thread names from agentos/.
        plain = ('MainThread', 'Thread-3 (holder)', 'ThreadPoolExecutor-0_0', 'deploy-watchdog',
                 'worker-supervisor', 'flight-recorder', 'cooccurrence-rebuild', 'agentos-engine-auth',
                 'agentos-egress-proxy', 'agentos-groom-evidence', 'repo-identity-probe',
                 'brain-driver-brain', 'notification-heartbeat')
        self.assertEqual([_safe_thread_name(name) for name in plain], list(plain))
        # Identifiers go: a digit in a run of 8 or more, or any run of 20 or more.
        self.assertEqual([_safe_thread_name(name) for name in (
            '0123abcdef99-x', 'bad\nname', 'oracle-planning-01kzcg18', 'dispatch-lease-abcdefghijklmnopqrstu',
            'aBcDeFgHiJkLmNoPqRsTuV', 'repo-link-0f3a9c1d')],
            ['<id>-x', '<id>', 'oracle-<id>', 'dispatch-<id>', '<id>', 'repo-<id>'])

    def test_stack_and_log_line_carry_no_sql_text_or_bound_values(self):
        with self.captured_stderr() as stderr:
            self._write_and_hold(3.0)
        holds = self.new_holds()
        self.assertEqual(len(holds), 1, holds)
        evidence = stderr.getvalue() + repr(holds[0])
        self.assertIn('_write_and_hold', evidence)
        for forbidden in (self.SECRET, 'journal_heads', 'SELECT', 'INSERT', 'FOR UPDATE', 'fixture.hold',
                          str(self.scope.workspace), str(self.project), str(self.scope.principal)):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, evidence)
