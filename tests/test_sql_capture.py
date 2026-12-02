"""Socket-free capture contracts plus one disposable PostgreSQL integration case."""

import datetime
import decimal
import importlib.util
import json
from pathlib import Path
import sys
import threading
import types
import unittest
from unittest.mock import patch
import uuid

from agentos.storage import sql_capture
from agentos.storage.query_metrics import COUNTERS, QueryMetrics
from agentos.storage.sql_capture import Binding, CaptureError, Site, capture, group
from tests.native_case import native_database

try:
    from psycopg import sql as psycopg_sql
    from psycopg.types.json import Jsonb
except ImportError:  # pragma: no cover - the driver is optional
    psycopg_sql = Jsonb = None

HERE = 'tests/test_sql_capture.py'
SELECT = 'SELECT id, value FROM rows WHERE owner = %s AND kind = %s'
NAMED = 'SELECT id FROM rows WHERE owner = %(owner)s'
INSERT = 'INSERT INTO rows (id, value) VALUES (%s, %s)'
FAIL = 'SELECT broken FROM rows WHERE id = %s'


class InertError(Exception):
    def __init__(self, message, sqlstate=None):
        super().__init__(message)
        self.sqlstate = sqlstate


class InertCursor:
    """psycopg.Cursor stand-in: execute returns the cursor, executemany None."""

    def __init__(self, connection, *, name=None):
        self.connection, self.server_name = connection, name
        self.statusmessage, self.rowcount = None, -1

    def execute(self, query, params=None, *, prepare=None):
        self.connection.run(query, params)
        self.statusmessage, self.rowcount = 'SELECT 1', 1
        return self

    def executemany(self, query, params_seq, *, returning=False):
        count = 0
        for params in params_seq:
            self.connection.run(query, params)
            count += 1
        self.statusmessage, self.rowcount = 'INSERT 0 1', count


class InertServerCursor(InertCursor):
    """psycopg.ServerCursor stand-in: execute declares a portal."""

    def execute(self, query, params=None, *, prepare=None):
        self.connection.run(query, params)
        self.statusmessage, self.rowcount = 'DECLARE CURSOR', 0
        return self


def load_metrics_cursor():
    psycopg = types.ModuleType('psycopg')
    psycopg.Cursor, psycopg.ServerCursor = InertCursor, InertServerCursor
    pool = types.ModuleType('psycopg_pool')
    pool.ConnectionPool, pool.PoolTimeout = object, TimeoutError
    spec = importlib.util.spec_from_file_location(
        'agentos.storage.metrics_cursor', Path(sql_capture.__file__).with_name('metrics_cursor.py'))
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {'psycopg': psycopg, 'psycopg_pool': pool}):
        spec.loader.exec_module(module)
    return module


METRICS_CURSOR = load_metrics_cursor()


class InertConnection:
    def __init__(self, failures=None):
        self.statements, self.failures, self.gate = [], dict(failures or {}), None
        METRICS_CURSOR.configure(self, QueryMetrics())

    def cursor(self, name=None):
        factory = self.server_cursor_factory if name else self.cursor_factory
        return factory(self, name=name)

    def run(self, query, params):
        if self.gate is not None:
            self.gate()
        self.statements.append((query, params))
        failure = isinstance(query, str) and (
            self.failures.get((query, repr(params))) or self.failures.get(query))
        if failure:
            raise failure


def here():
    """The line after the caller's current line: where its statement runs."""
    return sys._getframe(1).f_lineno + 1


def counters(conn):
    rows = conn.query_metrics.snapshot()['top_frequent']
    return sorted((row['identity'], [row[key] for key in COUNTERS if not key.endswith('_ms')])
                  for row in rows)


class CountingBatch:
    """An iterable that proves the driver input is iterated once, item by item."""

    def __init__(self, items):
        self.items, self.iterations, self.served = list(items), 0, 0

    def __iter__(self):
        self.iterations += 1
        for item in self.items:
            self.served += 1
            yield item


class CaptureRecordTests(unittest.TestCase):
    def test_capture_is_disabled_by_default_and_passes_driver_inputs_through(self):
        conn = InertConnection()
        batch = [(1, 'a'), (2, 'b')]
        with patch.object(InertCursor, 'executemany', autospec=True,
                          side_effect=lambda cursor, query, params_seq: self.assertIs(params_seq, batch)) as many:
            conn.cursor().executemany(INSERT, batch)
        many.assert_called_once()
        conn.cursor().execute(SELECT, ('owner', 'kind'))
        self.assertFalse(hasattr(conn, sql_capture.ATTRIBUTE))
        self.assertEqual(sql_capture.ATTRIBUTE, 'sql_capture')
        self.assertEqual(sum(row[1][0] for row in counters(conn)), 2)

    def test_ordinary_and_named_cursors_keep_sql_typed_bindings_sites_and_outcomes(self):
        conn = InertConnection()
        moment = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
        ident = uuid.UUID(int=7)
        values = ['a', 'b']
        with capture(conn) as session:
            cursor = conn.cursor()
            first = here()
            result = cursor.execute(SELECT, (7, None, True, decimal.Decimal('1.5'), moment, ident, values, b'x'))
            named_line = here()
            named = conn.cursor('portal').execute(NAMED, {'owner': 'owner-1'})
            values.append('mutated after execution')
        self.assertIs(result, cursor)
        self.assertIsInstance(named, InertServerCursor)
        plain, portal = session.records
        self.assertEqual((plain.seq, plain.method, plain.cursor, plain.sql, plain.form),
                         (0, 'execute', 'client', SELECT, 'str'))
        (bindings,) = plain.bindings
        self.assertEqual([binding.type for binding in bindings],
                         ['int', 'NoneType', 'bool', 'decimal.Decimal', 'datetime.datetime',
                          'uuid.UUID', 'list[str]', 'bytes'])
        self.assertEqual([binding.value for binding in bindings],
                         [7, None, True, decimal.Decimal('1.5'), moment, ident, ['a', 'b'], b'x'])
        self.assertEqual(plain.sites[0], Site(HERE, first, self._testMethodName))
        self.assertTrue(all(not site.path.startswith('/') for site in plain.sites))
        self.assertEqual((plain.outcome, plain.sqlstate, plain.error, plain.status, plain.rowcount),
                         ('ok', None, None, 'SELECT 1', 1))
        self.assertTrue(plain.complete)
        self.assertEqual((portal.seq, portal.cursor, portal.sql, portal.status), (1, 'named', NAMED, 'DECLARE CURSOR'))
        self.assertEqual(portal.bindings, ({'owner': Binding('str', 'owner-1')},))
        self.assertEqual(portal.sites[0], Site(HERE, named_line, self._testMethodName))
        self.assertEqual(sql_capture.signature(portal.bindings[0]), ('named', (('owner', 'str'),)))

    def test_composed_and_bytes_sql_capture_the_executable_text(self):
        class Composed:
            def __init__(self, text):
                self.text = text

            def as_string(self, context=None):
                return self.text

        conn = InertConnection()
        with capture(conn) as session:
            conn.cursor().execute(Composed('SELECT "value" FROM "rows" WHERE id = %s'), (1,))
            conn.cursor().execute(b'SELECT 1')
            conn.cursor().execute('SELECT 2')
        composed, raw, plain = session.records
        self.assertEqual((composed.sql, composed.form), ('SELECT "value" FROM "rows" WHERE id = %s', 'composed'))
        self.assertEqual((raw.sql, raw.form, raw.bindings), ('SELECT 1', 'bytes', (None,)))
        self.assertEqual((plain.sql, plain.form), ('SELECT 2', 'str'))
        self.assertTrue(all(record.complete for record in session.records))

    @unittest.skipIf(psycopg_sql is None, 'psycopg is not installed')
    def test_psycopg_composed_sql_and_wrapped_bindings(self):
        conn = InertConnection()
        query = psycopg_sql.SQL('SELECT {} FROM {} WHERE flag = {} AND doc @> %s').format(
            psycopg_sql.Identifier('value'), psycopg_sql.Identifier('rows'), psycopg_sql.Literal(3))
        document = {'k': [1, 'two']}
        with capture(conn) as session:
            conn.cursor().execute(query, (Jsonb(document),))
        (record,) = session.records
        self.assertIs(conn.statements[0][0], query)
        self.assertEqual(record.sql, 'SELECT "value" FROM "rows" WHERE flag = 3 AND doc @> %s')
        self.assertEqual(record.form, 'composed')
        (binding,) = record.bindings[0]
        self.assertEqual((binding.type, binding.value, binding.supported),
                         ('psycopg.types.json.Jsonb', document, True))
        self.assertIsNot(binding.value, document)

    def test_repeated_calls_keep_every_occurrence_in_execution_order(self):
        conn = InertConnection()
        with capture(conn) as session:
            loop = here()
            for owner in ('a', 'b', 'c'):
                conn.cursor().execute(SELECT, (owner, 'k'))
            other = here()
            conn.cursor().execute(SELECT, ('d', 'k'))
        self.assertEqual([record.seq for record in session.records], [0, 1, 2, 3])
        self.assertEqual([record.bindings[0][0].value for record in session.records], ['a', 'b', 'c', 'd'])
        (only,) = session.groups()
        self.assertEqual(only.occurrences, ((0, 0), (1, 0), (2, 0), (3, 0)))
        self.assertEqual([chain[0].line for chain in only.sites], [loop + 1, other])
        self.assertTrue(only.complete)

    def test_executemany_records_each_consumed_set_in_one_pass(self):
        conn = InertConnection()
        batch = CountingBatch([(1, 'a'), (2, None), (3, 'c')])
        with capture(conn) as session:
            cursor = conn.cursor()
            result = cursor.executemany(INSERT, batch)
            cursor.executemany(INSERT, params_seq=[(4, 'd')])
        self.assertIsNone(result)
        self.assertEqual((batch.iterations, batch.served), (1, 3))
        self.assertEqual(conn.statements[:3], [(INSERT, item) for item in batch.items])
        many, keyword = session.records
        self.assertEqual((many.method, many.outcome, many.rowcount, many.complete), ('executemany', 'ok', 3, True))
        self.assertEqual([[binding.value for binding in bindings] for bindings in many.bindings],
                         [[1, 'a'], [2, None], [3, 'c']])
        self.assertEqual(keyword.bindings[0][0].value, 4)
        groups = session.groups()
        self.assertEqual([item.occurrences for item in groups], [((0, 0), (0, 2), (1, 0)), ((0, 1),)])
        self.assertEqual([item.signature for item in groups],
                         [('positional', ('int', 'str')), ('positional', ('int', 'NoneType'))])


class CaptureFailureTests(unittest.TestCase):
    def test_batches_abandoned_before_consumption_or_after_draining_are_incomplete(self):
        conn = InertConnection()
        source = CountingBatch([(1, 'a'), (2, 'b')])
        failure = InertError('pipeline failure', '23505')

        def drained(cursor, query, params_seq):
            list(params_seq)
            raise failure

        with capture(conn) as session:
            with patch.object(InertCursor, 'executemany', autospec=True, return_value='driver-result'):
                self.assertEqual(conn.cursor().executemany(INSERT, source), 'driver-result')
            self.assertEqual((source.iterations, source.served), (0, 0))
            with patch.object(InertCursor, 'executemany', autospec=True, side_effect=drained):
                with self.assertRaises(InertError) as caught:
                    conn.cursor().executemany(INSERT, source)
        self.assertIs(caught.exception, failure)
        self.assertEqual([record.incomplete for record in session.records],
                         [('interrupted_batch',), ('interrupted_batch',)])
        self.assertEqual([len(record.bindings) for record in session.records], [0, 2])
        self.assertEqual((source.iterations, source.served), (1, 2))

    def test_driver_exception_and_sqlstate_are_preserved_unchanged(self):
        failure = InertError('relation "rows" has no column broken', '42703')
        with_capture, without = InertConnection({FAIL: failure}), InertConnection({FAIL: failure})
        sessions = []
        for conn in (with_capture, without):
            with self.subTest(captured=conn is with_capture):
                with capture(conn) if conn is with_capture else _null() as session:
                    sessions.append(session)
                    conn.cursor().execute(SELECT, ('a', 'b'))
                    with self.assertRaises(InertError) as caught:
                        conn.cursor().execute(FAIL, (1,))
                    conn.cursor().execute(SELECT, ('c', 'd'))
                self.assertIs(caught.exception, failure)
                self.assertEqual(str(caught.exception), 'relation "rows" has no column broken')
                self.assertFalse(hasattr(caught.exception, '__notes__'))
        self.assertEqual(counters(with_capture), counters(without))
        session = sessions[0]
        ok, failed, after = session.records
        self.assertEqual((failed.outcome, failed.sqlstate, failed.error, failed.status, failed.rowcount),
                         ('error', '42703', 'tests.test_sql_capture.InertError', None, None))
        self.assertTrue(failed.complete)
        self.assertEqual([record.seq for record in session.records], [0, 1, 2])
        self.assertEqual([record.outcome for record in (ok, after)], ['ok', 'ok'])

    def test_partial_batch_failure_is_interrupted_and_never_reads_ahead(self):
        failure = InertError('duplicate key', '23505')
        conn = InertConnection({(INSERT, repr((2, 'b'))): failure})
        source = iter([(1, 'a'), (2, 'b'), (3, 'c')])
        with capture(conn) as session:
            with self.assertRaises(InertError) as caught:
                conn.cursor().executemany(INSERT, source)
        self.assertIs(caught.exception, failure)
        self.assertEqual(next(source), (3, 'c'))
        (record,) = session.records
        self.assertEqual((record.outcome, record.sqlstate), ('error', '23505'))
        self.assertEqual([[binding.value for binding in bindings] for bindings in record.bindings],
                         [[1, 'a'], [2, 'b']])
        self.assertEqual(record.incomplete, ('interrupted_batch',))
        self.assertFalse(session.groups()[0].complete)

    def test_a_failing_batch_source_reaches_the_caller_as_itself(self):
        failure = ValueError('source broke')

        def source():
            yield (1, 'a')
            raise failure

        conn = InertConnection()
        with capture(conn) as session:
            with self.assertRaises(ValueError) as caught:
                conn.cursor().executemany(INSERT, source())
        self.assertIs(caught.exception, failure)
        (record,) = session.records
        self.assertEqual((record.outcome, record.error, len(record.bindings)), ('error', 'ValueError', 1))
        self.assertIn('interrupted_batch', record.incomplete)

    def test_unsupported_inputs_and_capture_faults_are_explicitly_incomplete(self):
        class Opaque:
            pass

        class Broken:
            def as_string(self, context=None):
                raise ValueError('cannot render secret-literal')

        conn = InertConnection()
        opaque = Opaque()
        with capture(conn) as session:
            conn.cursor().execute(opaque)
            conn.cursor().execute(opaque)
            conn.cursor().execute(SELECT, (Opaque(), 'k'))
            conn.cursor().execute(SELECT, {1, 2})
            conn.cursor().execute(Broken(), (1,))
            with self.assertRaises(TypeError):
                conn.cursor().executemany(INSERT)
            with patch.object(sql_capture, '_sites', side_effect=RuntimeError('frames')):
                conn.cursor().execute(SELECT, ('a', 'b'))
            conn.cursor().execute(b'\xff')
        self.assertEqual(len(conn.statements), 7)
        reasons = [record.incomplete for record in session.records]
        self.assertEqual(reasons, [
            ('unsupported_sql:tests.test_sql_capture.CaptureFailureTests.'
             'test_unsupported_inputs_and_capture_faults_are_explicitly_incomplete.<locals>.Opaque',)] * 2 + [
            ('unsupported_binding:0',), ('unsupported_params:set',), ('capture_error:sql:ValueError',),
            ('unsupported_params:missing',),
            ('capture_error:sites:RuntimeError', 'no_repository_site'),
            ('capture_error:sql:UnicodeDecodeError',)])
        self.assertNotIn('secret-literal', json.dumps(reasons))
        self.assertFalse(session.records[2].bindings[0][0].supported)
        self.assertEqual(session.records[2].bindings[0][0].type, 'tests.test_sql_capture.CaptureFailureTests.'
                         'test_unsupported_inputs_and_capture_faults_are_explicitly_incomplete.<locals>.Opaque')
        groups = session.groups()
        # Unrenderable statements never merge, even the same object twice.
        self.assertEqual([item.occurrences for item in groups[:2]], [((0, 0),), ((1, 0),)])
        self.assertEqual(sorted(occurrence for item in groups for occurrence in item.occurrences),
                         [(seq, None if seq == 5 else 0) for seq in range(8)])
        self.assertTrue(all(not item.complete for item in groups))


class GroupingTests(unittest.TestCase):
    def workload(self, conn):
        conn.cursor().execute("SELECT id FROM rows WHERE status = 'open' AND owner = %s", ('a',))
        conn.cursor().execute("SELECT id FROM rows WHERE status = 'closed' AND owner = %s", ('a',))
        conn.cursor().execute('SELECT id FROM "rows" WHERE owner = %s', ('a',))
        conn.cursor().execute('SELECT id FROM "rows_archive" WHERE owner = %s', ('a',))
        conn.cursor().execute(SELECT, (1, 'k'))
        conn.cursor().execute(SELECT, ('1', 'k'))
        conn.cursor().execute(SELECT, (True, 'k'))
        conn.cursor().execute(SELECT, (None, 'k'))
        conn.cursor().execute(SELECT, ([1], 'k'))
        conn.cursor().execute(SELECT, (['1'], 'k'))
        conn.cursor('portal').execute(SELECT, (1, 'k'))
        conn.cursor().execute(NAMED, {'owner': 'a'})
        conn.cursor().execute(NAMED, {'owner': 1})
        conn.cursor().execute(SELECT, (2, 'other'))

    def test_only_identical_templates_with_identical_binding_types_merge(self):
        conn = InertConnection()
        with capture(conn) as session:
            self.workload(conn)
        groups = session.groups()
        self.assertEqual(len(groups), 13)
        self.assertEqual([item.occurrences for item in groups if len(item.occurrences) > 1], [((4, 0), (13, 0))])
        self.assertEqual(sorted(occurrence for item in groups for occurrence in item.occurrences),
                         [(seq, 0) for seq in range(14)])
        self.assertEqual(len({item.key for item in groups}), 13)

    def test_grouping_is_deterministic_across_sessions(self):
        first, second = InertConnection(), InertConnection()
        with capture(first) as one:
            self.workload(first)
        with capture(second) as two:
            self.workload(second)
        self.assertEqual(one.groups(), group(one.records))
        self.assertEqual([(item.key, item.occurrences) for item in one.groups()],
                         [(item.key, item.occurrences) for item in two.groups()])


class CaptureSessionTests(unittest.TestCase):
    def test_session_state_is_released_on_exit_even_after_an_error(self):
        conn = InertConnection()
        with self.assertRaises(KeyError):
            with capture(conn) as session:
                conn.cursor().execute(SELECT, ('a', 'b'))
                raise KeyError('test body failed')
        self.assertFalse(hasattr(conn, sql_capture.ATTRIBUTE))
        self.assertTrue(session.closed)
        self.assertEqual(session._pending, [])
        conn.cursor().execute(SELECT, ('after', 'exit'))
        self.assertEqual(len(session.records), 1)
        with capture(conn) as again:
            conn.cursor().execute(SELECT, ('c', 'd'))
        self.assertEqual([record.seq for record in again.records], [0])

    def test_an_execution_in_flight_at_exit_is_marked_unfinished(self):
        conn = InertConnection()
        started, release = threading.Event(), threading.Event()

        def gate():
            started.set()
            release.wait(5)

        def run():
            conn.cursor().execute(SELECT, ('a', 'b'))

        conn.gate = gate
        with capture(conn) as session:
            worker = threading.Thread(target=run)
            worker.start()
            self.assertTrue(started.wait(5))
        release.set()
        worker.join(5)
        (record,) = session.records
        self.assertEqual((record.outcome, record.incomplete), ('pending', ('unfinished_at_session_exit',)))

    def test_one_session_per_connection(self):
        conn = InertConnection()
        with capture(conn) as session:
            with self.assertRaises(CaptureError):
                with capture(conn):
                    pass
            self.assertIs(getattr(conn, sql_capture.ATTRIBUTE), session)
        self.assertFalse(hasattr(conn, sql_capture.ATTRIBUTE))

    def test_concurrent_sessions_on_separate_connections_stay_isolated(self):
        barrier, results, errors = threading.Barrier(6), {}, []

        def run(index):
            try:
                conn = InertConnection()
                with capture(conn) as session:
                    barrier.wait(5)
                    for step in range(20):
                        conn.cursor().execute(SELECT, (index, step))
                results[index] = session.records
            except BaseException as exc:  # surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(index,)) for index in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(errors, [])
        for index, records in results.items():
            self.assertEqual([record.seq for record in records], list(range(20)))
            self.assertEqual([[binding.value for binding in record.bindings[0]] for record in records],
                             [[index, step] for step in range(20)])

    def test_shared_connection_threads_record_every_execution_once(self):
        conn = InertConnection()
        with capture(conn) as session:
            threads = [threading.Thread(target=lambda index=index: [
                conn.cursor().execute(SELECT, (index, step)) for step in range(25)]) for index in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        records = session.records
        self.assertEqual(sorted(record.seq for record in records), list(range(100)))
        self.assertEqual(sorted(tuple(binding.value for binding in record.bindings[0]) for record in records),
                         sorted((index, step) for index in range(4) for step in range(25)))

    def test_sql_and_bindings_stay_out_of_metrics_logs_and_reprs(self):
        secret = 'binding-secret-value'
        literal = "SELECT id FROM rows WHERE token = 'literal-secret' AND owner = %s"
        with_capture, without = InertConnection(), InertConnection()
        with self.assertNoLogs(level='DEBUG'):
            with capture(with_capture) as session:
                with_capture.cursor().execute(literal, (secret,))
                with_capture.cursor().executemany(INSERT, [(1, secret)])
        without.cursor().execute(literal, (secret,))
        without.cursor().executemany(INSERT, [(1, secret)])
        self.assertEqual(counters(with_capture), counters(without))
        exposed = json.dumps(with_capture.query_metrics.snapshot()) + repr(session.records) + repr(session.groups())
        self.assertNotIn(secret, exposed)
        self.assertNotIn('literal-secret', exposed)
        self.assertEqual(session.records[0].sql, literal)


class NativeCaptureTests(unittest.TestCase):
    def test_two_connection_corpus_restores_and_replays_completed_captures(self):
        from agentos.storage import sql_corpus
        from agentos.storage.metrics_cursor import configure
        import psycopg
        from psycopg import sql
        from psycopg.types.json import Jsonb

        insert = 'INSERT INTO corpus_rows VALUES (%s, %s, %s)'
        composed = sql.SQL('SELECT {}, {}, {} FROM {} ORDER BY id').format(
            sql.Identifier('id'), sql.Identifier('label'), sql.Identifier('amount'),
            sql.Identifier('corpus_rows'))
        named = 'SELECT label FROM corpus_rows WHERE id >= %(minimum)s ORDER BY id'
        typed = 'SELECT %s::date, %s::jsonb'
        expected_ids = ['first', 'second']
        sessions, results = [], {}
        with native_database() as (dsn, first), psycopg.connect(dsn, autocommit=True) as second:
            connections = dict(zip(expected_ids, (first, second)))
            for identity, conn in connections.items():
                conn.execute('CREATE TEMP TABLE corpus_rows (id integer PRIMARY KEY, label text, amount numeric)')
                configure(conn, QueryMetrics())
                rows = [(1, identity + '-a', decimal.Decimal('1.25')),
                        (2, identity + '-b', decimal.Decimal('2.50'))]
                with conn.transaction(), capture(conn) as session:
                    with self.assertRaises(sql_corpus.CorpusError):
                        sql_corpus.aggregate({identity: session}, expected_sessions=[identity])
                    with conn.cursor() as cursor:
                        cursor.executemany(insert, iter(rows))
                        cursor.execute(composed)
                        self.assertEqual(cursor.fetchall(), rows)
                        cursor.execute(typed, (datetime.date(2026, 1, 2), Jsonb({'synthetic': [1, None]})))
                        self.assertEqual(cursor.fetchone(), (datetime.date(2026, 1, 2), {'synthetic': [1, None]}))
                    with conn.cursor(name='collect_' + identity) as cursor:
                        cursor.execute(named, {'minimum': 1})
                        results[identity] = cursor.fetchall()
                    with self.assertRaises(psycopg.errors.DivisionByZero), conn.transaction():
                        conn.cursor().execute('SELECT %s::integer / 0', (1,))
                sessions.append((identity, session))

            corpus = sql_corpus.loads(sql_corpus.dumps(sql_corpus.aggregate(
                sessions, expected_sessions=expected_ids)), expected_sessions=expected_ids)
            self.assertEqual([record.seq for session in corpus.sessions for record in session.records],
                             list(range(5)) * 2)
            self.assertEqual(corpus.groups[0].occurrences,
                             (('first', 0, 0), ('first', 0, 1), ('second', 0, 0), ('second', 0, 1)))
            self.assertEqual(len(corpus.groups), 5)
            for session in corpus.sessions:
                conn = connections[session.identity]
                conn.execute('TRUNCATE corpus_rows')
                with conn.transaction(), capture(conn) as replay:
                    for index, record in enumerate(session.records):
                        with conn.cursor(name=f'replay_{index}' if record.cursor == 'named' else '') as cursor:
                            params = [sql_corpus.restore_bindings(item) for item in record.bindings]
                            if record.outcome == 'error':
                                with self.assertRaises(psycopg.errors.DivisionByZero) as caught, conn.transaction():
                                    cursor.execute(record.sql, params[0])
                                self.assertEqual(caught.exception.sqlstate, record.sqlstate)
                            elif record.method == 'executemany':
                                cursor.executemany(record.sql, iter(params))
                            else:
                                cursor.execute(record.sql, params[0])
                                actual = cursor.fetchall()
                                if record.cursor == 'named':
                                    self.assertEqual(actual, results[session.identity])
                                elif record.form == 'composed':
                                    self.assertEqual(actual, [(1, session.identity + '-a', decimal.Decimal('1.25')),
                                                              (2, session.identity + '-b', decimal.Decimal('2.50'))])
                                else:
                                    self.assertEqual(actual, [(datetime.date(2026, 1, 2), {'synthetic': [1, None]})])
                self.assertEqual([(item.outcome, item.sqlstate, item.error) for item in replay.records],
                                 [(item.outcome, item.sqlstate, item.error) for item in session.records])
                self.assertTrue(all(item.complete for item in replay.records))

            with capture(first) as incomplete:
                with self.assertRaises(psycopg.errors.UniqueViolation), first.transaction():
                    first.cursor().executemany(insert, [(3, 'duplicate', 1), (3, 'duplicate', 2)])
            self.assertIn('interrupted_batch', incomplete.records[0].incomplete)
            with self.assertRaises(sql_corpus.CorpusError):
                sql_corpus.aggregate([sessions[0], ('second', incomplete)], expected_sessions=expected_ids)

    def test_real_measured_cursors_composed_sql_and_batch_replay_evidence(self):
        # This fixture always starts its own local cluster. Missing binaries
        # and driver dependencies are errors, never skips or an external DSN.
        from agentos.storage.metrics_cursor import ClientCursor, StreamingCursor, configure
        from psycopg import sql

        with native_database() as (_, conn):
            conn.execute('CREATE TEMP TABLE capture_rows (id integer PRIMARY KEY, label text, amount numeric)')
            configure(conn, QueryMetrics())
            batch = CountingBatch([(1, 'synthetic-a', decimal.Decimal('1.25')),
                                   (2, 'synthetic-b', decimal.Decimal('2.50'))])
            insert = 'INSERT INTO capture_rows (id, label, amount) VALUES (%s, %s, %s)'
            composed = sql.SQL('SELECT {}, {}, {}, {} FROM {} WHERE id >= %s ORDER BY id').format(
                sql.Identifier('id'), sql.Identifier('label'), sql.Identifier('amount'),
                sql.Literal('synthetic-literal'), sql.Identifier('capture_rows'))
            named_sql = 'SELECT id, label FROM capture_rows WHERE id >= %(minimum)s ORDER BY id'
            sites = []
            # Named cursors require a transaction; capture does not manage it.
            with conn.transaction(), capture(conn) as session:
                with conn.cursor() as ordinary:
                    self.assertIsInstance(ordinary, ClientCursor)
                    sites.append(here())
                    result = ordinary.executemany(insert, batch)
                    self.assertIsNone(result)
                    sites.append(here())
                    result = ordinary.execute(composed, (1,))
                    self.assertIs(result, ordinary)
                    self.assertEqual(ordinary.fetchall(), [
                        (1, 'synthetic-a', decimal.Decimal('1.25'), 'synthetic-literal'),
                        (2, 'synthetic-b', decimal.Decimal('2.50'), 'synthetic-literal')])
                    sites.append(here())
                    ordinary.execute(composed, (2,))
                    self.assertEqual(ordinary.fetchone()[0], 2)
                with conn.cursor(name='capture_portal') as named:
                    self.assertIsInstance(named, StreamingCursor)
                    sites.append(here())
                    result = named.execute(named_sql, {'minimum': 1})
                    self.assertIs(result, named)
                    self.assertEqual(named.fetchall(), [(1, 'synthetic-a'), (2, 'synthetic-b')])
                # A savepoint retains a real server error without aborting the
                # enclosing transaction or changing the caller's exception.
                with self.assertRaises(Exception) as caught, conn.transaction():
                    sites.append(here())
                    conn.cursor().execute('SELECT %s::integer / 0', (1,))
                self.assertEqual(caught.exception.sqlstate, '22012')
                self.assertFalse(hasattr(caught.exception, '__notes__'))
                sites.append(here())
                result = conn.execute('SELECT count(*) FROM capture_rows')
                self.assertEqual(result.fetchone(), (2,))
            records = session.records
            self.assertEqual([record.seq for record in records], list(range(6)))
            self.assertTrue(all(record.complete for record in records))
            self.assertEqual([record.sites[0] for record in records],
                             [Site(HERE, line, self._testMethodName) for line in sites])
            self.assertTrue(all(site.line > 0 and not site.path.startswith('/')
                                for record in records for site in record.sites))
            many, first, repeat, portal, failed, after = records
            self.assertEqual((batch.iterations, batch.served), (1, 2))
            self.assertEqual((many.sql, many.method, many.outcome, many.rowcount),
                             (insert, 'executemany', 'ok', 2))
            self.assertEqual(many.bindings, tuple(tuple(Binding(kind, value)
                for kind, value in zip(('int', 'str', 'decimal.Decimal'), row)) for row in batch.items))
            expected = ('SELECT "id", "label", "amount", \'synthetic-literal\' FROM '
                        '"capture_rows" WHERE id >= %s ORDER BY id')
            self.assertEqual((first.sql, first.form, first.cursor), (expected, 'composed', 'client'))
            self.assertEqual(first.bindings, ((Binding('int', 1),),))
            self.assertEqual(repeat.bindings, ((Binding('int', 2),),))
            self.assertEqual((portal.sql, portal.cursor, portal.outcome), (named_sql, 'named', 'ok'))
            self.assertEqual(portal.bindings, ({'minimum': Binding('int', 1)},))
            self.assertEqual((failed.outcome, failed.sqlstate, failed.error),
                             ('error', '22012', 'psycopg.errors.DivisionByZero'))
            self.assertEqual((after.outcome, after.sqlstate, after.rowcount), ('ok', None, 1))
            groups = session.groups()
            self.assertEqual([entry.occurrences for entry in groups],
                             [((0, 0), (0, 1)), ((1, 0), (2, 0)), ((3, 0),), ((4, 0),), ((5, 0),)])
            self.assertEqual(len(groups[1].sites), 2)
            self.assertTrue(session.closed)
            self.assertFalse(hasattr(conn, sql_capture.ATTRIBUTE))
            diagnostics = json.dumps(conn.query_metrics.snapshot())
            for private in ('capture_rows', 'synthetic-a', 'synthetic-literal'):
                self.assertNotIn(private, diagnostics)


class _null:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


if __name__ == '__main__':
    unittest.main()
