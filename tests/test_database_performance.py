"""Portable tests use only disposable files, counters and inert threads."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
import time
from types import SimpleNamespace
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch
from uuid import uuid4

from agentos.storage import performance_history as history
from agentos.storage import query_pages
from agentos.storage.performance import Collector
from agentos.storage.performance_sources import delta
from agentos.storage.query_metrics import LABEL_LIMIT, QueryMetrics
from agentos.storage.query_pages import PAGE_SIZE, complete_rows

QUERY = 'SELECT id,value FROM rows WHERE owner=%s ORDER BY id'


def setUpModule():
    if root := os.environ.get('AGENTOS_STATE_ROOT'):
        Path(root).mkdir(parents=True, exist_ok=True, mode=0o700)


class FakeDatabaseError(Exception):
    def __init__(self, message, sqlstate=None):
        super().__init__(message)
        self.sqlstate = sqlstate


def tuple_row(cursor):
    return tuple


def dict_row(cursor):
    return lambda values: dict(zip(cursor.connection.columns, values))


class FakeCursor:
    """psycopg.Cursor stand-in: one execution transfers the whole result."""

    def __init__(self, connection, *, name=None, row_factory=None):
        self.connection, self.server_name, self.row_factory = connection, name, row_factory
        self.statusmessage, self.rowcount, self.result, self.sizes, self.closed = None, -1, [], [], False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.closed = True

    def execute(self, query, params=None):
        rows = self.connection.run(self, query, params)
        self.statusmessage, self.rowcount = f'SELECT {len(rows)}', len(rows)
        self.result = [self.row_factory(self)(row) for row in rows]
        return self

    def fetchmany(self, size=0):
        self.sizes.append(size)
        if self.connection.fetch_failure:
            raise self.connection.fetch_failure
        page, self.result = self.result[:size], self.result[size:]
        return page

    def fetchall(self):
        page, self.result = self.result, []
        return page


class FakeServerCursor(FakeCursor):
    """psycopg.ServerCursor stand-in: DECLARE once, then one FETCH per page."""

    @property
    def name(self):
        return self.server_name

    def execute(self, query, params=None):
        self.connection.portals[self.name] = self.connection.run(self, query, params)
        self.statusmessage, self.rowcount = 'DECLARE CURSOR', 0
        return self

    def fetchmany(self, size=0):
        self.sizes.append(size)
        self.connection.run(self, f'FETCH FORWARD {size} FROM "{self.name}"', None)
        if self.name not in self.connection.portals:
            raise FakeDatabaseError(f'cursor "{self.name}" does not exist', '34000')
        rows = self.connection.portals[self.name]
        page, self.connection.portals[self.name] = rows[:size], rows[size:]
        return [self.row_factory(self)(row) for row in page]


def load_metrics_cursor():
    """Run metrics_cursor over inert psycopg seams, never the installed driver."""
    psycopg = types.ModuleType('psycopg')
    psycopg.Cursor, psycopg.ServerCursor = FakeCursor, FakeServerCursor
    pool = types.ModuleType('psycopg_pool')
    pool.ConnectionPool, pool.PoolTimeout = object, TimeoutError
    spec = importlib.util.spec_from_file_location(
        'agentos.storage.metrics_cursor', Path(query_pages.__file__).with_name('metrics_cursor.py'))
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {'psycopg': psycopg, 'psycopg_pool': pool}):
        spec.loader.exec_module(module)
    return module


METRICS_CURSOR = load_metrics_cursor()


class FakeConnection:
    columns = ('id', 'value')

    def __init__(self, rows=(), row_factory=tuple_row):
        self.rows, self.row_factory, self.fetch_failure = list(rows), row_factory, None
        self.statements, self.portals, self.cursors, self.failures = [], {}, [], {}
        self.commits = self.rollbacks = 0
        METRICS_CURSOR.configure(self, QueryMetrics())

    def cursor(self, name=None, *, row_factory=None):
        factory = self.server_cursor_factory if name else self.cursor_factory
        self.cursors.append(factory(self, name=name, row_factory=row_factory or self.row_factory))
        return self.cursors[-1]

    def execute(self, query, params=None):
        return self.cursor().execute(query, params)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def run(self, cursor, query, params):
        self.statements.append((query, params))
        # Model the incident: a statement on another cursor leaves an open
        # named portal unusable, so its next FETCH fails with 34000.
        self.portals = {name: rows for name, rows in self.portals.items() if name == cursor.server_name}
        if query in self.failures:
            raise self.failures[query]
        return list(self.rows) if query == QUERY else []


def previous_complete_rows(conn, query, parameters=()):
    """The named-server-cursor loop that #1168 replaced."""
    connection = getattr(conn, 'connection', conn)
    with connection.cursor(name='complete_' + uuid4().hex, row_factory=conn.row_factory) as named:
        named.execute(query, parameters)
        while rows := named.fetchmany(PAGE_SIZE):
            yield from rows


def interleaved(read, conn, statement='SELECT 1 FROM other WHERE id=%s'):
    """Consume ``read`` while another cursor issues a statement on every page."""
    result = []
    for index, row in enumerate(read):
        result.append(row)
        if index % PAGE_SIZE == 0:
            conn.execute(statement, (index,))
    return result


def notes(exc):
    return '\n'.join(getattr(exc, '__notes__', ()))


class CompleteRowsTests(unittest.TestCase):
    def test_statement_on_another_cursor_during_paging_keeps_every_row(self):
        rows = [(index, f'v{index}') for index in range(3 * PAGE_SIZE + 5)]
        conn = FakeConnection(rows)
        self.assertEqual(interleaved(complete_rows(conn, QUERY, ('owner',)), conn), rows)
        self.assertEqual(conn.statements.count((QUERY, ('owner',))), 1)
        self.assertEqual(conn.complete_reads, [])
        # The same fake fails the previous named FETCH loop exactly as #1168 did.
        conn = FakeConnection(rows)
        with self.assertRaises(FakeDatabaseError) as caught:
            interleaved(previous_complete_rows(conn, QUERY, ('owner',)), conn)
        self.assertEqual(caught.exception.sqlstate, '34000')

    def test_pages_match_a_single_fetch_at_empty_and_exact_boundaries(self):
        self.assertEqual(PAGE_SIZE, 1000)
        for count in (0, 1, PAGE_SIZE - 1, PAGE_SIZE, PAGE_SIZE + 1, 3 * PAGE_SIZE, 3 * PAGE_SIZE + 7):
            with self.subTest(count=count):
                rows = [(count - index, f'v{index}') for index in range(count)]
                conn = FakeConnection(rows)
                result = list(complete_rows(conn, QUERY, ('owner',)))
                read = conn.cursors[0]
                self.assertEqual(result, conn.execute(QUERY, ('owner',)).fetchall())
                self.assertEqual(result, rows)
                # Every full or partial page, then the empty page that ends it.
                self.assertEqual(read.sizes, [PAGE_SIZE] * (-(-count // PAGE_SIZE) + 1))
                self.assertIsNone(read.server_name)
                self.assertTrue(read.closed)

    def test_parameters_and_row_format_follow_connection_and_cursor_inputs(self):
        parameters = {'owner': 'owner'}
        conn = FakeConnection([(1, 'a'), (2, 'b')], row_factory=dict_row)
        self.assertEqual(list(complete_rows(conn, QUERY, parameters)),
                         [{'id': 1, 'value': 'a'}, {'id': 2, 'value': 'b'}])
        self.assertIs(conn.statements[0][1], parameters)
        self.assertIs(conn.cursors[0].row_factory, dict_row)
        # A dict-row cursor on a tuple-row connection keeps its own row shape.
        conn = FakeConnection([(1, 'a')])
        caller = conn.cursor(row_factory=dict_row)
        self.assertEqual(list(complete_rows(caller, QUERY, ('owner',))), [{'id': 1, 'value': 'a'}])
        self.assertEqual(list(complete_rows(conn, QUERY)), [(1, 'a')])
        self.assertEqual(conn.statements, [(QUERY, ('owner',)), (QUERY, ())])
        self.assertIsNot(conn.cursors[1], caller)
        self.assertEqual((caller.sizes, caller.closed), ([], False))

    def test_transaction_stays_with_caller_and_own_cursor_always_closes(self):
        conn = FakeConnection([(index, 'v') for index in range(PAGE_SIZE + 1)])
        list(complete_rows(conn, QUERY, ('owner',)))
        stream = complete_rows(conn, QUERY, ('owner',))
        next(stream)
        self.assertFalse(conn.cursors[-1].closed)
        stream.close()
        conn.failures[QUERY] = FakeDatabaseError('fixture failure', '57014')
        with self.assertRaises(FakeDatabaseError):
            list(complete_rows(conn, QUERY, ('owner',)))
        self.assertEqual(len(conn.cursors), 3)
        self.assertTrue(all(cursor.closed for cursor in conn.cursors))
        self.assertEqual((conn.commits, conn.rollbacks), (0, 0))
        self.assertEqual(conn.statements.count((QUERY, ('owner',))), 3)
        self.assertEqual(conn.complete_reads, [])

    def test_failure_names_the_read_and_the_secret_free_interleaving_statement(self):
        conn = FakeConnection([(index, 'v') for index in range(2 * PAGE_SIZE)])
        statement = "SELECT 1 FROM roles WHERE token=%s AND note='hunter2' AND body=$x$pw$x$"
        stream = complete_rows(conn, QUERY, ('owner-secret',))
        next(stream)
        conn.execute(statement, ('bound-secret',))
        conn.fetch_failure = FakeDatabaseError('connection lost', '08006')
        with self.assertRaises(FakeDatabaseError) as caught:
            list(stream)
        self.assertEqual(caught.exception.sqlstate, '08006')
        detail = notes(caught.exception)
        self.assertRegex(detail, r'complete_rows cursor complete_[0-9a-f]{32} sqlstate 08006')
        self.assertIn("interleaving statement SELECT 1 FROM roles WHERE token=%s AND note='?' AND body='?'", detail)
        for secret in ('hunter2', 'pw', 'bound-secret', 'owner-secret'):
            self.assertNotIn(secret, detail)
        self.assertEqual(conn.complete_reads, [])

    def assert_redacted_cursor_failure(self, sql, secrets, expected):
        conn = FakeConnection([(index, 'v') for index in range(PAGE_SIZE + 1)])
        stream = complete_rows(conn, QUERY, ('owner-secret',))
        next(stream)
        conn.execute(sql, ('bound-secret',))
        read = conn.complete_reads[0]
        identifier = read['name']
        self.assertIs(read['cursor'], conn.cursors[0])
        self.assertRegex(identifier, r'^complete_[0-9a-f]{32}$')
        # Inspect both surfaces while the read is still active, before failure.
        for text in (query_pages.statement(sql), read['interleaved']):
            self.assertEqual(text, expected)
            self.assertIn('SELECT 1 FROM roles WHERE token=%s', text)
            for secret in (*secrets, 'owner-secret', 'bound-secret'):
                self.assertNotIn(secret, text)
        failure = FakeDatabaseError('connection lost', '08006')
        conn.fetch_failure = failure
        with self.assertRaises(FakeDatabaseError) as caught:
            list(stream)
        self.assertIs(caught.exception, failure)
        self.assertEqual(caught.exception.sqlstate, '08006')
        detail = notes(caught.exception)
        self.assertIn(f'complete_rows cursor {identifier} sqlstate 08006', detail)
        self.assertIn(f'interleaving statement {expected}', detail)
        for secret in (*secrets, 'owner-secret', 'bound-secret'):
            self.assertNotIn(secret, detail)
        self.assertTrue(conn.cursors[0].closed)
        self.assertEqual(conn.complete_reads, [])

    def test_comments_never_reach_active_diagnostics_or_failure_notes(self):
        prefix = 'SELECT 1 FROM roles WHERE token=%s'
        cases = (
            ('/* BLOCK_CREDENTIAL */', ('BLOCK_CREDENTIAL',)),
            ("/* OUTER_CREDENTIAL /* NESTED_CREDENTIAL */ TAIL_CREDENTIAL ' $$ -- */",
             ('OUTER_CREDENTIAL', 'NESTED_CREDENTIAL', 'TAIL_CREDENTIAL')),
            ('-- LINE_CREDENTIAL\n', ('LINE_CREDENTIAL',)),
            ('-- CRLF_CREDENTIAL\r\n', ('CRLF_CREDENTIAL',)),
            ('-- CR_CREDENTIAL\r', ('CR_CREDENTIAL',)),
            ('/* FIRST_CREDENTIAL */ -- SECOND_CREDENTIAL\n',
             ('FIRST_CREDENTIAL', 'SECOND_CREDENTIAL')),
        )
        for comment, secrets in cases:
            with self.subTest(comment=comment):
                self.assert_redacted_cursor_failure(
                    prefix + comment + 'AND active=%s', secrets, prefix + ' AND active=%s')

    def test_string_literals_never_reach_active_diagnostics_or_failure_notes(self):
        prefix = 'SELECT 1 FROM roles WHERE token=%s AND note='
        cases = (
            ("'lead''ORDINARY_CREDENTIAL /* -- $$ */'", ('ORDINARY_CREDENTIAL',)),
            (r"E'lead\'ESCAPED_CREDENTIAL''DOUBLED_CREDENTIAL\\tail'",
             ('ESCAPED_CREDENTIAL', 'DOUBLED_CREDENTIAL')),
            (r"e'lead\'LOWERCASE_CREDENTIAL''LOWER_DOUBLED_CREDENTIAL'",
             ('LOWERCASE_CREDENTIAL', 'LOWER_DOUBLED_CREDENTIAL')),
            ("$$DOLLAR_CREDENTIAL ' -- /* $$", ('DOLLAR_CREDENTIAL',)),
            ("$Tag_1$TAGGED_CREDENTIAL $$ ' -- /* $wrong$ $Tag_1$", ('TAGGED_CREDENTIAL',)),
            ("$_tag$UNDERSCORE_CREDENTIAL$_tag$", ('UNDERSCORE_CREDENTIAL',)),
            (r"E'/* -- \'DELIMITER_CREDENTIAL $tag$'", ('DELIMITER_CREDENTIAL',)),
        )
        for literal, secrets in cases:
            with self.subTest(literal=literal):
                self.assert_redacted_cursor_failure(
                    prefix + literal + ' AND active=%s', secrets, prefix + "'?' AND active=%s")
        # Delimiters inside quoted identifiers are structural SQL, not comments.
        self.assertEqual(query_pages.statement('SELECT "a--b/*c" FROM "d""e"'),
                         'SELECT "a--b/*c" FROM "d""e"')

    def test_unterminated_comments_and_literals_redact_the_remaining_tail(self):
        prefix = 'SELECT 1 FROM roles WHERE token=%s'
        for comment in ('/* UNTERMINATED_CREDENTIAL',
                        '/* outer /* inner */ UNTERMINATED_CREDENTIAL',
                        '-- UNTERMINATED_CREDENTIAL'):
            with self.subTest(comment=comment):
                self.assert_redacted_cursor_failure(
                    prefix + comment, ('UNTERMINATED_CREDENTIAL',), prefix)
        for literal in ("'lead''UNTERMINATED_CREDENTIAL", r"E'lead\'UNTERMINATED_CREDENTIAL",
                        "e'lead''UNTERMINATED_CREDENTIAL\\", '$$UNTERMINATED_CREDENTIAL',
                        '$tag$UNTERMINATED_CREDENTIAL$TAG$', '"UNTERMINATED_CREDENTIAL'):
            with self.subTest(literal=literal):
                placeholder = '"?"' if literal.startswith('"') else "'?'"
                self.assert_redacted_cursor_failure(
                    prefix + ' AND note=' + literal, ('UNTERMINATED_CREDENTIAL',),
                    prefix + ' AND note=' + placeholder)

    def test_failures_keep_type_and_sqlstate_without_leaking_into_the_next_read(self):
        conn = FakeConnection([(1, 'a')])
        conn.failures[QUERY] = FakeDatabaseError('first', '40001')
        stream = complete_rows(conn, QUERY, ('owner',))
        with self.assertRaises(FakeDatabaseError) as first:
            next(stream)
        conn.failures[QUERY] = KeyError('second')
        with self.assertRaises(KeyError) as second:
            list(complete_rows(conn, QUERY, ('owner',)))
        self.assertIn('sqlstate 40001', notes(first.exception))
        self.assertNotIn('sqlstate', notes(second.exception))
        for caught in (first, second):
            self.assertIn('interleaving statement unknown', notes(caught.exception))
        # A statement observed by an earlier read does not reach a later one.
        conn = FakeConnection([(1, 'a'), (2, 'b')])
        stream = complete_rows(conn, QUERY, ('owner',))
        next(stream)
        conn.execute('SELECT 2')
        list(stream)
        conn.failures[QUERY] = FakeDatabaseError('later', '55P03')
        with self.assertRaises(FakeDatabaseError) as later:
            list(complete_rows(conn, QUERY, ('owner',)))
        self.assertIn('interleaving statement unknown', notes(later.exception))
        self.assertEqual(conn.complete_reads, [])

    def test_server_cursor_name_and_composed_statements_are_identified(self):
        conn = FakeConnection()
        conn.failures[QUERY] = FakeDatabaseError('fixture failure')
        with patch.object(conn, 'cursor', lambda row_factory: FakeConnection.cursor(conn, 'portal_7', row_factory=row_factory)):
            with self.assertRaises(FakeDatabaseError) as caught:
                list(complete_rows(conn, QUERY))
        self.assertIn('complete_rows cursor portal_7: interleaving statement unknown', notes(caught.exception))
        Composed = type('Composed', (), {'__str__': lambda self: "Literal('secret')"})
        self.assertEqual(query_pages.statement(Composed()), '<Composed statement>')
        self.assertEqual(query_pages.statement(b"SELECT  'x'\n FROM t"), "SELECT '?' FROM t")
        self.assertEqual(len(query_pages.statement('SELECT ' + 'x' * 500)), 243)


def sample(process='one', role='serve', observed=100):
    return dict(process=process, role=role, observed_at=observed, database='database',
        workspace='workspace', principal='principal', queries={}, pool={},
        shared={'marker': process} if role == 'serve' else {})


class QueryTests(unittest.TestCase):
    def test_labels_failures_rows_and_top_lists_are_bounded_and_secret_free(self):
        metrics = QueryMetrics()
        for index in range(LABEL_LIMIT + 20):
            # Literal templates in a caller's code object are eligible. SQL
            # assembled at runtime is not parsed or retained.
            namespace = {'metrics': metrics}
            exec(compile(f"label = metrics.label('SELECT {index}')", '<fixture>', 'exec'), namespace)
            metrics.record(namespace['label'], elapsed=index / 1000, failed=index == 2,
                           sqlstate='55P03' if index == 2 else None)
        dynamic = 'SELECT ' + str(object())
        self.assertEqual(metrics.label(dynamic), 'other')
        metrics.record('other', elapsed=.001, fetch=True, rows=3)
        with metrics.suspended():
            self.assertIsNone(metrics.label('SELECT 1'))
        result = metrics.snapshot()
        self.assertEqual(result['labels'], LABEL_LIMIT)
        self.assertEqual(result['totals']['calls'], LABEL_LIMIT + 20)
        self.assertEqual(result['totals']['failures'], 1)
        self.assertEqual(result['totals']['fetched_rows'], 3)
        self.assertEqual(result['totals']['lock_unavailable'], 1)
        self.assertLessEqual(len(result['top_slow']), 10)
        self.assertNotIn('SELECT', json.dumps(result))

    def test_concurrent_updates_and_suspension_do_not_drop_other_threads(self):
        metrics = QueryMetrics()
        label = metrics.label('SELECT %s')
        def update(_):
            for _ in range(100):
                metrics.record(label, elapsed=.001)
        with metrics.suspended(), ThreadPoolExecutor(4) as executor:
            list(executor.map(update, range(4)))
        self.assertEqual(metrics.snapshot()['totals']['calls'], 400)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        clock = patch.object(history.time, 'time', return_value=1000)
        clock.start()
        self.addCleanup(clock.stop)

    def test_restart_age_sample_byte_and_incarnation_bounds(self):
        now = 100000
        rows = [sample(str(index % 6), observed=now - 2000 + index) for index in range(2000)]
        rows.append(sample('ancient', observed=now - history.MAX_AGE - 1))
        with patch.object(history, 'MAX_BYTES', 20000), patch.object(history, 'MAX_SAMPLES', 100):
            encoded = history.bounded(rows, now)
            self.assertLessEqual(len(encoded), 20000)
            kept = json.loads(encoded)['samples']
            self.assertLessEqual(len(kept), 100)
            self.assertLessEqual(len({s['process'] for s in kept}), history.MAX_PROCESSES)
            self.assertNotIn('ancient', {s['process'] for s in kept})

    def test_private_atomic_publication_recovery_and_no_shared_counter_summing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            history.publish(root, sample())
            directory = root / 'database-performance'
            self.assertEqual((directory.stat().st_mode & 0o777), 0o700)
            for path in directory.iterdir():
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            history.publish(root, sample('worker', 'worker', 101))
            history.publish(root, sample('restart', observed=102))
            result = history.report(root, database='database', workspace='workspace', principal='principal', now=103)
            self.assertEqual(result['shared']['marker'], 'restart')
            self.assertEqual(len(result['processes']), 3)
            self.assertFalse(history.report(root, database='other', workspace='workspace', principal='principal', now=103)['available'])
            for invalid in ('{', 'null', '{"schema":"wrong","samples":[]}',
                            json.dumps({'schema': history.SCHEMA, 'samples': [sample() | {'shared': []}]})):
                (directory / 'history.json').write_text(invalid)
                self.assertEqual(history.read(root), [])
                history.publish(root, sample(observed=104))
                self.assertEqual(len(history.read(root)), 1)
            self.assertLessEqual(len(list(directory.iterdir())), 3)

    def test_delayed_publisher_does_not_erase_newer_process_observations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            history.publish(root, sample('new', observed=103))
            history.publish(root, sample('slow', observed=100))
            self.assertEqual([row['process'] for row in history.read(root)], ['slow', 'new'])

    def test_symlinks_unsafe_permissions_and_oversized_samples_are_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            history.publish(root, sample())
            path = root / 'database-performance' / 'history.json'
            target = root / 'untouched'
            target.write_text('sentinel')
            path.unlink()
            path.symlink_to(target)
            with self.assertRaises(OSError):
                history.publish(root, sample())
            self.assertEqual(history.read(root), [])
            self.assertEqual(target.read_text(), 'sentinel')
            path.unlink()
            history.publish(root, sample())
            path.chmod(0o644)
            self.assertEqual(history.read(root), [])
            with self.assertRaises(OSError):
                history.publish(root, sample())
            linked = root / 'linked'
            linked.symlink_to(root, target_is_directory=True)
            self.assertEqual(history.read(linked), [])
            with self.assertRaises(ValueError):
                history.publish(root, sample() | {'queries': 'x' * history.MAX_SAMPLE_BYTES})

    def test_concurrent_publishers_leave_whole_samples_and_fixed_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            history.publish(root, sample())
            def write(index):
                try:
                    history.publish(root, sample(str(index), observed=100 + index))
                except BlockingIOError:
                    pass  # An optional observation may lose the writer lease.
            with ThreadPoolExecutor(4) as executor:
                list(executor.map(write, range(20)))
            rows = history.read(root)
            self.assertTrue(rows)
            self.assertTrue(all(row['shared']['marker'] == row['process'] for row in rows))
            self.assertLessEqual(len({s['process'] for s in rows}), history.MAX_PROCESSES)
            self.assertLessEqual(len(list((root / 'database-performance').iterdir())), 3)


def hold(held=6.0, ended=1000):
    return {'held_seconds': held, 'wait_seconds': 0.5, 'thread': 'serve', 'stack': ['agentos/x.py:1:f'],
            'caller': 'agentos/x.py:1:f', 'budget': 'interactive', 'pid': 1, 'rolled_back': False,
            'ended_at': ended}


class LongHoldFileTests(unittest.TestCase):
    def test_rows_append_rotate_once_and_read_newest_last_within_the_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertEqual(history.read_long_holds(root), [])
            row_bytes = len(json.dumps(hold(), separators=(',', ':'))) + 1
            with patch.object(history, 'LONG_HOLDS_MAX_BYTES', row_bytes * 3):
                for index in range(8):
                    history.append_long_hold(root, hold(ended=index))
            directory = root / 'database-performance'
            current = (directory / 'long-holds.jsonl').read_bytes()
            previous = (directory / 'long-holds.jsonl.1').read_bytes()
            self.assertLessEqual(len(current), row_bytes * 3)
            self.assertEqual(len(previous.splitlines()), 3)
            self.assertFalse((directory / 'long-holds.jsonl.2').exists())
            for name in ('long-holds.jsonl', 'long-holds.jsonl.1', '.holds-lock'):
                self.assertEqual((directory / name).stat().st_mode & 0o777, 0o600)
            rows = history.read_long_holds(root)
            self.assertEqual([row['ended_at'] for row in rows], [3, 4, 5, 6, 7])
            self.assertEqual([row['ended_at'] for row in history.read_long_holds(root, limit=2)], [6, 7])
            with self.assertRaisesRegex(ValueError, 'metrics.sample_too_large'):
                history.append_long_hold(root, hold() | {'stack': ['x' * 9000]})
            with open(directory / 'long-holds.jsonl', 'ab') as stream:
                stream.write(b'{not json\n' + json.dumps({'held_seconds': 'no'}).encode() + b'\n')
            self.assertEqual([row['ended_at'] for row in history.read_long_holds(root)], [3, 4, 5, 6, 7])
            section = history.long_holds_section(root, limit=3)
            self.assertEqual(section['source'], 'database-performance/long-holds.jsonl')
            self.assertEqual(section['max_rows'], 3)
            self.assertEqual(section['threshold_seconds'], 5.0)
            self.assertEqual([row['ended_at'] for row in section['rows']], [5, 6, 7])
            for key in ('held_seconds', 'wait_seconds', 'thread', 'stack', 'caller', 'budget', 'pid'):
                self.assertIn(key, section['rows'][0])

    def test_unreadable_roots_and_symlinked_files_read_as_empty(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertEqual(history.read_long_holds(root / 'missing'), [])
            history.append_long_hold(root, hold())
            directory = root / 'database-performance'
            (directory / 'long-holds.jsonl').rename(directory / 'elsewhere')
            (directory / 'long-holds.jsonl').symlink_to(directory / 'elsewhere')
            with self.assertRaises(OSError):
                history.append_long_hold(root, hold())
            self.assertEqual(history.read_long_holds(root), [])


class CollectionTests(unittest.TestCase):
    def test_failed_thread_start_does_not_break_the_owning_loop(self):
        from types import SimpleNamespace
        collector = Collector(SimpleNamespace(database=None, scope=None, project=None, state_root=None), 'worker')
        with patch.object(threading.Thread, 'start', side_effect=RuntimeError('fixture exhaustion')):
            collector.schedule()
        self.assertIsNone(collector.thread)
        collector.close()

    def test_counter_resets_unknowns_scopes_and_negative_growth(self):
        prior = dict(available=True, reset=['one'], scope='database', observed_at=1, values={'bytes': 100, 'wal': 20})
        current = prior | {'observed_at': 2, 'values': {'bytes': 90, 'wal': 25}}
        self.assertEqual(delta(current, prior, ('bytes', 'wal'), signed=('bytes',))['values'], {'bytes': -10, 'wal': 5})
        for changed in ({'reset': ['two']}, {'scope': 'different'}, {'available': False},
                        {'observed_at': 0}, {'values': {'bytes': 90, 'wal': 10}}):
            self.assertFalse(delta(current | changed, prior, ('bytes', 'wal'), signed=('bytes',))['available'])

    def test_scheduling_has_no_inline_collection_and_close_joins_the_writer(self):
        from types import SimpleNamespace
        graph = SimpleNamespace(database=None, scope=None, project=None, state_root=None)
        collector = Collector(graph, 'serve')
        entered, release = threading.Event(), threading.Event()
        calls = []
        def collect():
            calls.append(threading.get_ident())
            entered.set()
            release.wait(3)
            return sample()
        with patch.object(collector, 'collect', side_effect=collect), patch('agentos.storage.performance.publish') as publish:
            collector.schedule()
            self.assertTrue(entered.wait(3))
            for _ in range(10):
                collector.schedule()
            self.assertEqual(len(calls), 1)
            self.assertNotEqual(calls[0], threading.get_ident())
            release.set()
            collector.close()
            self.assertFalse(collector.thread.is_alive())
            collector.schedule()
            self.assertLessEqual(publish.call_count, 1)
            self.assertEqual(len(calls), 1)


from agentos import slowdown_ideas as slowdown
from agentos.log_signals import LogMonitor, normalized_statement, SCHEMA as LOG_SCHEMA
from tests.native_case import NativeCase


def statement_sample(at, calls, total, shape=QUERY, reset='fixture-reset'):
    return dict(available=True, observed_at=at, reset=reset, source='fixture counters', statements=[dict(
        statement=normalized_statement(shape), calls=calls, total_ms=total,
        incarnations=[['fixture-query', '2026-01-01']])])


class SlowdownEvidenceTests(unittest.TestCase):
    def test_full_identity_is_redacted_stable_and_not_a_prefix(self):
        prefix = 'SELECT ' + ','.join('column_' + str(i) for i in range(20)) + ' FROM records WHERE '
        left = normalized_statement(prefix + "one=42 AND token='literal-secret' /* hidden-comment */")
        right = normalized_statement(prefix + 'two=$1 AND token=$2')
        self.assertEqual(left[:80], right[:80])
        self.assertNotEqual(left, right)
        self.assertNotIn('literal-secret', left)
        self.assertNotIn('hidden-comment', left)
        self.assertEqual(left, normalized_statement(left))
        self.assertEqual(normalized_statement("SELECT E'escape\\\\secret', $tag$dollar-secret$tag$, -1.25e3"),
                         normalized_statement('select $1, $2, -$3'))
        self.assertIsNone(normalized_statement('SELECT ' + 'x' * 17000))
        self.assertNotEqual(normalized_statement('SELECT "MixedCase" FROM t'),
                            normalized_statement('SELECT "mixedcase" FROM t'))

    def test_weekly_means_use_counter_differences_with_complete_reset_baselines(self):
        samples = [statement_sample(0, 100, 200), statement_sample(slowdown.WEEK, 110, 300),
                   statement_sample(2 * slowdown.WEEK, 112, 362)]
        evidence = slowdown.weekly_regressions(samples)
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]['calls'], 2)
        self.assertEqual(evidence[0]['mean_ms'], 31)
        self.assertEqual(evidence[0]['previous']['mean_ms'], 10)
        for change in ('missing', 'reset', 'decrease', 'evicted', 'below', 'unknown'):
            altered = json.loads(json.dumps(samples))
            if change == 'missing':
                altered.pop(0)
            elif change == 'reset':
                altered[1]['reset'] = 'new-reset'
            elif change == 'decrease':
                altered[1]['statements'][0]['calls'] = 99
            elif change == 'evicted':
                altered[-1]['statements'][0]['incarnations'][0][1] = 'new-stats-since'
            elif change == 'below':
                altered[-1]['statements'][0]['total_ms'] = 339
            else:
                for sample_ in altered:
                    sample_['reset'] = None
            self.assertEqual(slowdown.weekly_regressions(altered), [], change)

    def test_daily_history_is_private_bounded_restart_safe_and_scope_bound(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT')) as root:
            for day in range(30):
                rows = history.statement_history(root, ['database', 'workspace', 'principal'],
                    statement_sample(day * 86400, day + 1, day * 100))
            self.assertLessEqual(len(rows), history.STATEMENT_DAYS)
            again = history.statement_history(root, ['database', 'workspace', 'principal'],
                statement_sample(29 * 86400 + 60, 999, 999))
            self.assertEqual(again, rows)
            path = Path(root) / 'database-performance' / history.STATEMENT_FILE
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertLessEqual(path.stat().st_size, history.MAX_BYTES)
            self.assertEqual(len(history.statement_history(root, ['other-database'], statement_sample(0, 1, 1))), 1)
            path.write_text('{broken')
            self.assertEqual(len(history.statement_history(root, ['other-database'], statement_sample(0, 1, 1))), 1)

    def test_monitor_keeps_distinct_full_shapes_and_matching_redacted_context(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT')) as root:
            monitor = LogMonitor(Path(root) / 'core', clock=lambda: 100)
            prefix = 'SELECT ' + 'x,' * 60 + 'a FROM items WHERE '
            for pid, suffix in ((11, "left_value='literal-secret'"), (12, 'right_value=42')):
                monitor.feed('postgres', f'[{pid}] ERROR: canceling statement due to statement timeout')
                monitor.feed('postgres', f'[{pid}] CONTEXT: SQL function "calling_function" password=secret-value')
                monitor.feed('postgres', f'[{pid}] STATEMENT: ' + prefix + suffix)
            rows = monitor.top_statements(100)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]['statement'][:80], rows[1]['statement'][:80])
            self.assertNotIn('literal-secret', json.dumps(rows))
            self.assertNotIn('secret-value', json.dumps(rows))
            self.assertIn('calling_function', json.dumps(rows))
            self.assertEqual(monitor.top_statements(701), [])


class SlowdownNativeTests(NativeCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Stand-in for the optional extension, in this disposable database
        # only. The actual collector SQL, role filter and read-only budgets run.
        cls.admin.execute('CREATE TABLE public.pg_stat_statements(queryid bigint, stats_since timestamptz, '
            'calls bigint,total_exec_time float8,query text,dbid oid,userid oid)')
        cls.admin.execute('CREATE TABLE public.pg_stat_statements_info(stats_reset timestamptz)')
        cls.admin.execute('GRANT SELECT ON public.pg_stat_statements,public.pg_stat_statements_info TO aos_runtime')

    def setUp(self):
        super().setUp()
        from agentos.idea_queue import IdeaQueue
        self.temporary = tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT'))
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.service = SimpleNamespace(graph=self.graph, state_root=self.root,
            idea_queue=IdeaQueue(self.graph, mission_row=lambda _: None))
        self.now = time.time()
        self.admin.execute('TRUNCATE public.pg_stat_statements,public.pg_stat_statements_info')
        self.admin.execute("INSERT INTO public.pg_stat_statements_info VALUES('2026-01-01')")
        self.enterContext(patch.dict(os.environ, {'AGENTOS_CORE_RELEASE_REPOSITORY': 'fixture/core'}))

    def log(self, query=QUERY, *, stack=()):
        directory = self.root / 'core'
        directory.mkdir(exist_ok=True)
        (directory / 'log-signals.json').write_text(json.dumps(dict(schema=LOG_SCHEMA,
            statement_timeouts=dict(statements=[dict(statement=normalized_statement(query), count=3,
                                                     last_at=self.now, stack=list(stack))]))))

    def count_statement(self, query=QUERY, *, calls=4, total=80, identity=1):
        self.admin.execute("INSERT INTO public.pg_stat_statements VALUES(%s,'2026-01-01',%s,%s,%s,"
            "(SELECT oid FROM pg_database WHERE datname=current_database()),"
            "(SELECT oid FROM pg_roles WHERE rolname='aos_runtime'))", (identity, calls, total, query))

    def ideas(self):
        return list(self.graph.iter_type('Idea'))

    def head(self):
        first = self.ideas()[-1]
        return self.service.idea_queue.resolve_lifecycle(first.id)[0]

    def test_each_trigger_queues_and_refreshes_one_append_only_idea(self):
        self.log(slowdown.LOCK_STATEMENT)
        self.count_statement(slowdown.LOCK_STATEMENT)
        result = slowdown.sweep(self.service, now=self.now)
        self.assertEqual(result['created'], 1, result)
        initial = self.head()
        unavailable = initial.payload['work_revision']['slowdown']
        self.assertFalse(unavailable['stack']['available'])
        self.assertTrue(unavailable['plan']['available'], unavailable['plan'])
        history.append_long_hold(self.root, hold(held=6, ended=self.now))
        result = slowdown.sweep(self.service, now=self.now + 1)
        self.assertEqual(result['refreshed'], 1, result)
        current = self.head()
        evidence = current.payload['work_revision']['slowdown']
        self.assertEqual(set(evidence['triggers']), {'statement_timeout', 'commit_order_hold'})
        self.assertTrue(evidence['stack']['available'])
        self.assertEqual(evidence['measurement']['calls'], 4)
        self.assertEqual(evidence['measurement']['mean_ms'], 20)
        self.assertEqual(evidence['measurement']['units'], 'milliseconds')
        self.assertIn('window', evidence['measurement'])
        self.assertEqual(self.graph.require(initial.id).payload, initial.payload)
        self.assertNotEqual(initial.id, current.id)
        samples = [statement_sample(self.now - 2 * slowdown.WEEK, 100, 200, slowdown.LOCK_STATEMENT),
                   statement_sample(self.now - slowdown.WEEK, 110, 300, slowdown.LOCK_STATEMENT),
                   statement_sample(self.now, 112, 362, slowdown.LOCK_STATEMENT)]
        with patch.object(slowdown, 'statement_history', return_value=samples):
            self.assertEqual(slowdown.sweep(self.service, now=self.now + 2)['refreshed'], 1)
        self.assertEqual(set(self.head().payload['work_revision']['slowdown']['triggers']),
                         {'statement_timeout', 'commit_order_hold', 'weekly_regression'})
        self.assertEqual(len(list(self.graph.iter_type('Event', payload={'kind': 'database.slowdown_identity'}))), 1)

    def test_unchanged_triggers_skip_the_writer_until_the_refresh_window_passes(self):
        self.log(slowdown.LOCK_STATEMENT)
        self.count_statement(slowdown.LOCK_STATEMENT)
        self.assertEqual(slowdown.sweep(self.service, now=self.now)['created'], 1)
        history.append_long_hold(self.root, hold(held=6, ended=self.now))
        self.assertEqual(slowdown.sweep(self.service, now=self.now + 1)['refreshed'], 1)
        refreshed = self.head()
        # Same triggers, new counters, inside the window: no writer transaction.
        self.count_statement(slowdown.LOCK_STATEMENT, calls=9, total=500, identity=2)
        with patch.object(self.graph, 'transaction', side_effect=AssertionError('writer lock taken')):
            self.assertEqual(slowdown.sweep(self.service, now=self.now + 60)['unchanged'], 1)
        self.assertEqual(self.head().id, refreshed.id)
        # After the window, fresh observations with changed counters refresh
        # once more as an evidence Event; only material evidence revises the Idea.
        later = self.now + slowdown.REFRESH_SECONDS + 1
        self.now = later
        self.log(slowdown.LOCK_STATEMENT)
        history.append_long_hold(self.root, hold(held=6, ended=later))
        events = lambda: list(self.graph.iter_type('Event', payload={'kind': 'database.slowdown_evidence'}))
        before = len(events())
        self.assertEqual(slowdown.sweep(self.service, now=later)['refreshed'], 1)
        self.assertEqual(self.head().id, refreshed.id)
        self.assertEqual(len(events()), before + 1)

    def test_counter_refreshes_take_one_short_lock_and_never_grow_the_lifecycle(self):
        from agentos.storage import database as storage_database
        events = lambda: list(self.graph.iter_type('Event', payload={'kind': 'database.slowdown_evidence'}))
        locks = patch.object(storage_database, '_note_commit_order_hold',
                             wraps=storage_database._note_commit_order_hold)
        with locks as held:
            self.log(slowdown.LOCK_STATEMENT)
            self.count_statement(slowdown.LOCK_STATEMENT)
            self.assertEqual(slowdown.sweep(self.service, now=self.now)['created'], 1)
            self.assertEqual(held.call_count, 1)
            history.append_long_hold(self.root, hold(held=6, ended=self.now))
            # A new trigger class revises the Idea inside the same single lock.
            self.assertEqual(slowdown.sweep(self.service, now=self.now + 1)['refreshed'], 1)
            self.assertEqual(held.call_count, 2)
            revised = self.head()
            _, lifecycle = self.service.idea_queue.resolve_lifecycle(revised.id)
            self.assertEqual(len(lifecycle), 2)
            for cycle in range(3):
                self.now += slowdown.REFRESH_SECONDS + 1
                self.log(slowdown.LOCK_STATEMENT)
                history.append_long_hold(self.root, hold(held=6, ended=self.now))
                self.count_statement(slowdown.LOCK_STATEMENT, calls=10 + cycle, total=900, identity=10 + cycle)
                before = held.call_count
                self.assertEqual(slowdown.sweep(self.service, now=self.now)['refreshed'], 1)
                self.assertEqual(held.call_count, before + 1)
                # Inside the window a counter change takes no write lock at all.
                self.count_statement(slowdown.LOCK_STATEMENT, calls=5, total=50, identity=20 + cycle)
                self.assertEqual(slowdown.sweep(self.service, now=self.now + 60)['unchanged'], 1)
                self.assertEqual(held.call_count, before + 1)
        head, ids = self.service.idea_queue.resolve_lifecycle(revised.id)
        self.assertEqual(head.id, revised.id)
        self.assertEqual(ids, lifecycle)
        self.assertEqual(len(events()), 4)

    def test_a_head_changed_after_the_snapshot_writes_nothing_and_retries(self):
        query = "SELECT * FROM graph_nodes WHERE id='conflict-literal'"
        self.log(query)
        with patch.object(slowdown, 'explain', return_value=slowdown.unavailable('fixture_plan_failure')):
            self.assertEqual(slowdown.sweep(self.service, now=self.now)['created'], 1)
        stale = self.head()
        edited = dict(stale.payload)
        edited['text'] = 'Owner context. ' + edited['text']
        self.service.idea_queue.append_revision(stale.id, expected_digest=stale.digest, payload=edited, actor='owner')
        self.log(query, stack=['agentos/calling.py:1:reader'])
        queue = self.service.idea_queue
        with patch.object(queue, 'resolve_lifecycle', return_value=(stale, {stale.id})):
            self.assertEqual(slowdown.sweep(self.service, now=self.now + 1)['unchanged'], 1)
        self.assertEqual(list(self.graph.iter_type('Event', payload={'kind': 'database.slowdown_evidence'})), [])
        self.assertEqual(slowdown.sweep(self.service, now=self.now + 2)['refreshed'], 1)
        self.assertTrue(self.head().payload['text'].startswith('Owner context.'))
        self.assertTrue(self.head().payload['work_revision']['slowdown']['stack']['available'])

    def test_concurrent_restarted_sweeps_full_shape_and_scope_deduplication(self):
        from agentos.idea_queue import IdeaQueue
        from agentos.storage.project_graph import ProjectGraph
        self.log('SELECT ' + 'x,' * 60 + 'a FROM items WHERE left_value=42')
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: slowdown.sweep(self.service, now=self.now), range(6)))
        self.assertEqual(sum(row['created'] for row in results), 1, results)
        self.assertEqual(sum(row['failed'] for row in results), 0, results)
        other_graph = ProjectGraph(self.database, self.scope, self.project)
        restarted = SimpleNamespace(graph=other_graph, state_root=self.root,
            idea_queue=IdeaQueue(other_graph, mission_row=lambda _: None))
        self.assertEqual(slowdown.sweep(restarted, now=self.now + 1)['created'], 0)
        self.log('SELECT ' + 'x,' * 60 + 'a FROM items WHERE right_value=42')
        self.assertEqual(slowdown.sweep(restarted, now=self.now + 2)['created'], 1)
        with patch.dict(os.environ, {'AGENTOS_CORE_RELEASE_REPOSITORY': 'fixture/other'}):
            self.assertEqual(slowdown.sweep(restarted, now=self.now + 3)['created'], 1)
        other_project = ProjectGraph(self.database, self.scope, self.private)
        scoped = SimpleNamespace(graph=other_project, state_root=self.root,
            idea_queue=IdeaQueue(other_project, mission_row=lambda _: None))
        self.assertEqual(slowdown.sweep(scoped, now=self.now + 4)['created'], 1)

    def test_nonexecuting_explain_redaction_and_paging_survive_failure(self):
        self.log("SELECT * FROM graph_nodes WHERE id='literal-secret'", stack=['agentos/caller.py:1:read'])
        self.count_statement("SELECT * FROM graph_nodes WHERE id='literal-secret'")
        result = slowdown.sweep(self.service, now=self.now)
        self.assertEqual(result['created'], 1, result)
        text = json.dumps(dict(self.head().payload))
        self.assertNotIn('literal-secret', text)
        evidence = self.head().payload['work_revision']['slowdown']
        self.assertTrue(evidence['plan']['available'], evidence['plan'])
        self.assertFalse(evidence['plan']['analyze'])
        self.assertFalse(self.database.transaction_active)
        # A forbidden statement is rejected before reaching PostgreSQL.
        for query in ('EXPLAIN ANALYZE SELECT 1', 'DELETE FROM graph_nodes',
                      'SELECT pg_sleep(10)', 'SELECT 1; SELECT 2'):
            self.assertFalse(slowdown.explain(self.graph, normalized_statement(query))['available'])
        self.assertFalse(slowdown.explain(self.graph, 'select * from missing_table')['available'])
        with self.graph.database.read_snapshot(self.scope) as conn:
            from agentos.storage.database import require_project
            require_project(conn, self.scope, self.project)
            rows = list(complete_rows(conn, 'SELECT n FROM generate_series(1,2010) n'))
        self.assertEqual(len(rows), 2010)
        with patch.object(slowdown, 'explain', return_value=slowdown.unavailable('fixture_failure')):
            self.assertEqual(slowdown.sweep(self.service, now=self.now + 1)['failed'], 0)
        self.assertEqual(slowdown.sweep(self.service, now=self.now + 2)['failed'], 0)

    def test_below_budget_and_missing_weekly_baselines_stay_clear(self):
        history.append_long_hold(self.root, hold(held=4, ended=self.now))
        self.count_statement()
        result = slowdown.sweep(self.service, now=self.now)
        self.assertEqual(result['created'], 0, result)
        self.assertEqual(self.ideas(), [])
        samples = [statement_sample(self.now - 2 * slowdown.WEEK, 100, 200),
                   statement_sample(self.now - slowdown.WEEK, 110, 300),
                   statement_sample(self.now, 112, 362)]
        with patch.object(slowdown, 'statement_history', return_value=samples):
            self.assertEqual(slowdown.sweep(self.service, now=self.now + 1)['created'], 1)
        self.assertIn('weekly_regression', self.head().payload['work_revision']['slowdown']['triggers'])

    def test_unavailable_evidence_is_filled_later_and_kept_after_failure(self):
        query = "SELECT * FROM graph_nodes WHERE id='hidden-literal'"
        self.log(query)
        with patch.object(slowdown, 'explain', return_value=slowdown.unavailable('fixture_plan_failure')):
            self.assertEqual(slowdown.sweep(self.service, now=self.now)['created'], 1)
        initial = self.head()
        evidence = initial.payload['work_revision']['slowdown']
        for key in ('measurement', 'stack', 'plan'):
            self.assertFalse(evidence[key]['available'])
            self.assertTrue(evidence[key]['reason'])
        # A human's introduction survives an automated evidence refresh.
        edited = dict(initial.payload)
        edited['text'] = 'Owner context. ' + edited['text']
        self.service.idea_queue.append_revision(initial.id, expected_digest=initial.digest,
            payload=edited, actor='owner')
        self.count_statement(query)
        self.log(query, stack=['agentos/calling.py:1:reader'])
        self.assertEqual(slowdown.sweep(self.service, now=self.now + 1)['refreshed'], 1)
        evidence = self.head().payload['work_revision']['slowdown']
        self.assertTrue(all(evidence[key]['available'] for key in ('measurement', 'stack', 'plan')))
        self.assertTrue(self.head().payload['text'].startswith('Owner context.'))
        with patch.object(slowdown, 'explain', return_value=slowdown.unavailable('fixture_plan_failure')):
            slowdown.sweep(self.service, now=self.now + 2)
        self.assertTrue(self.head().payload['work_revision']['slowdown']['plan']['available'])
        # Retirement keeps its lifecycle state; later evidence is linked as
        # an append-only Event and never creates a second queued Idea.
        self.service.idea_queue.retire(self.head().id, 'fixture complete', actor='owner')
        self.assertEqual(slowdown.sweep(self.service, now=self.now + 3)['created'], 0)
        self.assertEqual(self.head().payload['status'], 'retired')

    def test_plan_work_and_reads_are_bounded_and_deferred_shapes_get_a_turn(self):
        self.log()
        path = self.root / 'core' / 'log-signals.json'
        state = json.loads(path.read_text())
        state['statement_timeouts']['statements'] = [dict(statement=f'select * from fixture_{i}',
            count=1, last_at=self.now, stack=[]) for i in range(10)]
        path.write_text(json.dumps(state))
        active = []
        def planned(graph, shape):
            active.append(graph.database.transaction_active)
            return dict(available=True, text='fixture plan', analyze=False)
        with patch.object(slowdown, 'explain', side_effect=planned) as plans:
            result = slowdown.sweep(self.service, now=self.now)
            self.assertEqual(result['created'], slowdown.MAX_IDEAS)
            self.assertEqual(plans.call_count, slowdown.MAX_PLANS)
            slowdown.sweep(self.service, now=self.now + 60)
        self.assertFalse(any(active))
        markers = list(self.graph.iter_type('Event', payload={'kind': 'database.slowdown_identity'}))
        self.assertEqual(len(markers), 10)
        self.count_statement('SELECT * FROM graph_nodes WHERE id=$1', calls=2, total=10, identity=10)
        self.count_statement('SELECT * FROM graph_nodes WHERE id=$2', calls=8, total=90, identity=11)
        snapshot = slowdown.statement_snapshot(self.graph, self.now)
        self.assertEqual(len(snapshot['statements']), 1)
        self.assertEqual(snapshot['statements'][0]['calls'], 10)
        self.assertEqual(snapshot['statements'][0]['total_ms'], 100)

    def test_quiet_statement_retires_its_idea_and_reopens_a_new_one_when_slow_again(self):
        self.log()
        self.assertEqual(slowdown.sweep(self.service, now=self.now)['created'], 1)
        marker, = self.graph.iter_type('Event', payload={'kind': slowdown.IDENTITY})
        key, first = marker.payload['key'], marker.payload['idea_id']
        later = self.now + slowdown.QUIET_SECONDS + 60
        # Seen slow in this sweep: it stays open however old its evidence is.
        self.assertEqual(slowdown.close_quiet(self.service, later, {key}), dict(closed=0, busy=0))
        self.assertEqual(self.service.idea_queue.resolve_lifecycle(first)[0].payload['status'], 'queued')
        self.assertEqual(slowdown.close_quiet(self.service, later, set()), dict(closed=1, busy=0))
        head = self.service.idea_queue.resolve_lifecycle(first)[0]
        self.assertEqual(head.payload['status'], 'retired')
        self.assertIn('No slow observation', head.payload['retirement_reason'])
        # A closed statement is not read again.
        self.assertEqual(slowdown.close_quiet(self.service, later + 60, set()), dict(closed=0, busy=0))
        # The same statement slowing again opens a new Idea, which then refreshes normally.
        self.now = later + 120
        self.log()
        self.assertEqual(slowdown.sweep(self.service, now=self.now)['created'], 1)
        reopened, = self.graph.iter_type('Event', payload={'kind': slowdown.REOPENED})
        second = reopened.payload['idea_id']
        self.assertNotEqual(second, first)
        self.assertEqual(reopened.payload['key'], key)
        self.assertEqual(self.service.idea_queue.resolve_lifecycle(second)[0].payload['status'], 'queued')
        history.append_long_hold(self.root, hold(held=6, ended=self.now))
        self.log(slowdown.LOCK_STATEMENT)
        self.assertEqual(slowdown.sweep(self.service, now=self.now + 1)['created'], 1)  # a second statement
        self.assertEqual(len(list(self.graph.iter_type('Event', payload={'kind': slowdown.REOPENED}))), 1)

    def test_sweep_closes_quiet_ideas_at_most_once_an_interval(self):
        self.log()
        slowdown._closed_at.clear()
        result = slowdown.sweep(self.service, now=self.now)
        self.assertEqual(result['quiet'], dict(closed=0, busy=0))
        later = self.now + slowdown.QUIET_SECONDS + 60
        with patch.object(slowdown, 'close_quiet', wraps=slowdown.close_quiet) as close:
            slowdown.sweep(self.service, now=self.now + 60)
            self.assertEqual(close.call_count, 0)
            (self.root / 'core' / 'log-signals.json').unlink()
            self.assertEqual(slowdown.sweep(self.service, now=later)['quiet'], dict(closed=1, busy=0))
            self.assertEqual(close.call_count, 1)

    def test_collection_failure_leaves_paging_and_next_sweep_working(self):
        from agentos.system_health import SystemHealthPager
        pager = SystemHealthPager(self.service, interval=1)
        # Only isolate unrelated paging side effects; the sweep's actual
        # collection failure boundary and durable stamp remain exercised.
        with patch.object(pager, '_reconcile', return_value={'status': 'clear'}), \
                patch.object(pager, '_deploy_gate', return_value=None), \
                patch.object(pager, '_heartbeat', return_value=None), \
                patch('agentos.system_health.retain_product_readings', return_value={}), \
                patch('agentos.log_signals.retain_signals', return_value={}), \
                patch.object(slowdown, 'statement_snapshot', side_effect=RuntimeError('fixture')):
            result = pager.sweep(self.now)
        self.assertEqual(result['slowdown_ideas']['status'], 'degraded')
        self.assertEqual(result['worker_heartbeat_stale']['status'], 'clear')
        self.log()
        result = slowdown.sweep(self.service, now=self.now + 2)
        self.assertEqual(result['created'], 1, result)


if __name__ == '__main__':
    unittest.main()
