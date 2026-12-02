"""Socket-free contracts for portable, explicitly bounded SQL replay corpora."""

import copy
from dataclasses import replace
import datetime
import decimal
import json
import math
import unittest
import uuid
from zoneinfo import ZoneInfo

from agentos.storage import sql_corpus
from agentos.storage.sql_capture import Binding, capture
from tests.test_sql_capture import InertConnection, InertError, InertCursor
from unittest.mock import patch


class CorpusTests(unittest.TestCase):
    def collect(self):
        first, second = InertConnection({'SELECT %s / 0': InertError('failure', '22012')}), InertConnection()
        with capture(first) as alpha, capture(second) as beta:
            first.cursor().execute('SELECT %s', (1,))
            second.cursor().execute('SELECT %s', (2,))
            first.cursor().execute('SELECT  %s', (3,))
            first.cursor('portal').execute('SELECT %s', (4,))
            first.cursor().execute('SELECT %s', ('5',))
            first.cursor().execute('SELECT %(value)s', {'value': 6})
            first.cursor().execute("SELECT 'literal-a'")
            first.cursor().execute("SELECT 'literal-b'")
            first.cursor().execute('SELECT %s', (True,))
            first.cursor().executemany('SELECT %s', [(7,), ('eight',), (9,)])
            second.cursor().executemany('SELECT %s', [])
            second.cursor().execute('SELECT 1', ())
            second.cursor().execute('SELECT 1', {})
            with self.assertRaises(InertError):
                first.cursor().execute('SELECT %s / 0', (1,))
        return [('alpha', alpha), ('beta', beta)]

    def corpus(self):
        return sql_corpus.aggregate(self.collect(), expected_sessions=['alpha', 'beta'])

    def test_round_trip_preserves_every_session_record_source_outcome_and_shape(self):
        sessions = self.collect()
        corpus = sql_corpus.aggregate(sessions, expected_sessions=['beta', 'alpha'])
        payload = sql_corpus.dumps(corpus)
        restored = sql_corpus.loads(payload, expected_sessions=['alpha', 'beta'])
        self.assertEqual(corpus, restored)
        self.assertEqual(sql_corpus.dumps(restored), payload)
        self.assertEqual([item.records for item in restored.sessions], [item.records for _, item in sessions])
        self.assertEqual([item.identity for item in restored.sessions], ['alpha', 'beta'])
        failed = restored.sessions[0].records[-1]
        self.assertEqual((failed.outcome, failed.sqlstate, failed.error, failed.status, failed.rowcount),
                         ('error', '22012', 'tests.test_sql_capture.InertError', None, None))
        self.assertTrue(all(record.sites[0].path == 'tests/test_sql_corpus.py'
                            for session in restored.sessions for record in session.records))
        integer_group = next(group for group in restored.groups if group.sql == 'SELECT %s'
                             and group.cursor == 'client' and group.signature == ('positional', ('int',)))
        self.assertEqual(integer_group.occurrences,
                         (('alpha', 0, 0), ('alpha', 8, 0), ('alpha', 8, 2), ('beta', 0, 0)))
        self.assertEqual(len(integer_group.sites), 3)
        self.assertEqual(len(restored.groups), 12)
        self.assertEqual(json.loads(payload)['counts'],
                         {'sessions': 2, 'executions': 14, 'groups': 12, 'occurrences': 16})
        self.assertIn((('beta', 1, None),), [group.occurrences for group in restored.groups])
        # None, empty positional and empty named parameter sets remain distinct.
        self.assertEqual({group.signature for group in restored.groups if group.sql == 'SELECT 1'},
                         {('positional', ()), ('named', ())})

    def test_all_supported_scalar_and_nested_binding_types_restore_without_coercion(self):
        moment = datetime.datetime(2026, 11, 1, 1, 30, 2, 34,
                                   tzinfo=datetime.timezone(datetime.timedelta(hours=-4)), fold=1)
        values = (None, False, 12345678901234567890, -0.0, 'unicode: é\x00', b'\x00\xff',
                  decimal.Decimal('1.2300'), decimal.Decimal('NaN'), uuid.UUID(int=7),
                  datetime.date(2026, 1, 2), moment, datetime.time(3, 4, 5, 6, fold=1),
                  datetime.timedelta(days=-2, seconds=42, microseconds=99),
                  [1, 'two', None, (True, b'x')], (1, [2]), {'nested': [1, {'a': (False,)}]},
                  datetime.datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo('America/New_York'), fold=1),
                  datetime.time(3, tzinfo=datetime.timezone(datetime.timedelta(hours=2), 'test-zone')))
        conn = InertConnection()
        with capture(conn) as session:
            conn.cursor().execute('SELECT synthetic', values)
            conn.cursor().execute('SELECT special', (float('nan'), float('inf'), -float('inf')))
        corpus = sql_corpus.aggregate({'typed': session}, expected_sessions=['typed'])
        restored = sql_corpus.loads(sql_corpus.dumps(corpus), expected_sessions=['typed'])
        actual = sql_corpus.restore_bindings(restored.sessions[0].records[0].bindings[0])
        for original, result in zip(values, actual):
            with self.subTest(kind=type(original)):
                self.assertIs(type(result), type(original))
                if isinstance(original, decimal.Decimal):
                    self.assertEqual(result.as_tuple(), original.as_tuple())
                else:
                    self.assertEqual(result, original)
        self.assertEqual(actual[3].hex(), '-0x0.0p+0')
        self.assertEqual((actual[10].fold, actual[11].fold), (1, 1))
        self.assertEqual(actual[16].tzinfo.key, 'America/New_York')
        self.assertEqual(actual[17].tzname(), 'test-zone')
        actual[13].append('detached')
        self.assertEqual(values[13], [1, 'two', None, (True, b'x')])
        special = sql_corpus.restore_bindings(restored.sessions[0].records[1].bindings[0])
        self.assertTrue(math.isnan(special[0]))
        self.assertEqual(special[1:], (math.inf, -math.inf))
        self.assertIsNone(sql_corpus.restore_bindings(None))

    def test_json_adapters_and_named_parameters_restore_for_the_driver(self):
        from psycopg.types.json import Json, Jsonb

        document = {'a': [1, 'two', None]}
        conn = InertConnection()
        with capture(conn) as session:
            conn.cursor().execute('SELECT %(json)s, %(jsonb)s', {'json': Json(document), 'jsonb': Jsonb(document)})
        corpus = sql_corpus.aggregate({'json': session}, expected_sessions=['json'])
        restored = sql_corpus.loads(sql_corpus.dumps(corpus), expected_sessions=['json'])
        params = sql_corpus.restore_bindings(restored.sessions[0].records[0].bindings[0])
        self.assertIs(type(params['json']), Json)
        self.assertIs(type(params['jsonb']), Jsonb)
        self.assertEqual(params['json'].obj, document)
        self.assertEqual(params['jsonb'].obj, document)
        self.assertIsNot(params['jsonb'].obj, document)
        self.assertEqual([group.signature for group in restored.groups],
                         [('named', (('json', 'psycopg.types.json.Json'), ('jsonb', 'psycopg.types.json.Jsonb')))])

    def test_executable_text_groups_across_sql_forms_and_named_parameter_order(self):
        from psycopg import sql

        conn = InertConnection()
        with capture(conn) as session:
            conn.cursor().execute(sql.SQL('SELECT {}').format(sql.Identifier('value')))
            conn.cursor().execute(b'SELECT "value"')
            conn.cursor().execute('SELECT "value"')
            conn.cursor().execute('SELECT %(a)s, %(b)s', {'a': 1, 'b': 'two'})
            conn.cursor().execute('SELECT %(a)s, %(b)s', {'b': 'three', 'a': 2})
        corpus = sql_corpus.aggregate({'forms': session}, expected_sessions=['forms'])
        restored = sql_corpus.loads(sql_corpus.dumps(corpus), expected_sessions=['forms'])
        self.assertEqual([record.form for record in restored.sessions[0].records],
                         ['composed', 'bytes', 'str', 'str', 'str'])
        self.assertEqual([group.occurrences for group in restored.groups],
                         [(('forms', 0, 0), ('forms', 1, 0), ('forms', 2, 0)),
                          (('forms', 3, 0), ('forms', 4, 0))])

    def test_expected_identities_are_explicit_and_exact_and_duplicates_are_rejected(self):
        sessions = self.collect()
        for expected in ([], ['alpha'], ['alpha', 'beta', 'missing'], ['alpha', 'alpha'], 'alpha', [1]):
            with self.subTest(expected=expected), self.assertRaises(sql_corpus.CorpusError):
                sql_corpus.aggregate(sessions, expected_sessions=expected)
        for pairs in (sessions[:1], sessions + [sessions[0]], [('alpha', sessions[0][1]), ('beta', sessions[0][1])]):
            with self.subTest(pairs=len(pairs)), self.assertRaises(sql_corpus.CorpusError):
                sql_corpus.aggregate(pairs, expected_sessions=['alpha', 'beta'])
        with self.assertRaises(TypeError):
            sql_corpus.aggregate(sessions)
        with self.assertRaises(TypeError):
            sql_corpus.loads(sql_corpus.dumps(self.corpus()))
        with self.assertRaises(sql_corpus.CorpusError):
            sql_corpus.loads(sql_corpus.dumps(self.corpus()), expected_sessions=['alpha'])

    def test_open_unsupported_faulted_and_interrupted_captures_are_rejected(self):
        conn = InertConnection()
        with capture(conn) as session:
            conn.cursor().execute('SELECT 1')
            with self.assertRaisesRegex(sql_corpus.CorpusError, 'unfinished session'):
                sql_corpus.aggregate({'a': session}, expected_sessions=['a'])
        for action in (lambda: conn.cursor().execute(object()),
                       lambda: conn.cursor().execute('SELECT %s', (object(),)),
                       lambda: conn.cursor().execute('SELECT %s', {1, 2})):
            with self.subTest(action=action), capture(conn) as session:
                action()
            with self.assertRaises(sql_corpus.CorpusError):
                sql_corpus.aggregate({'a': session}, expected_sessions=['a'])
        with capture(conn) as session:
            with patch.object(InertCursor, 'executemany', autospec=True, return_value=None):
                conn.cursor().executemany('SELECT %s', [(1,)])
        with self.assertRaises(sql_corpus.CorpusError):
            sql_corpus.aggregate({'a': session}, expected_sessions=['a'])
        # Exit while execution is still pending, without involving sockets or threads.
        with capture(conn) as session:
            session.begin(conn.cursor(), InertCursor.execute, 'SELECT 1', (), {})
        with self.assertRaises(sql_corpus.CorpusError):
            sql_corpus.aggregate({'a': session}, expected_sessions=['a'])

    def test_loading_rejects_malformed_versions_and_json(self):
        document = json.loads(sql_corpus.dumps(self.corpus()))
        for version in (None, True, 1.0, '1', 0, 2, [], {}):
            invalid = {**document, 'version': version}
            with self.subTest(version=version), self.assertRaises(sql_corpus.CorpusError):
                sql_corpus.loads(json.dumps(invalid), expected_sessions=['alpha', 'beta'])
        for payload in ('{}', 'null', '[]', '{', '{"version":1,"version":1}',
                        '{"value":NaN}', '{"value":Infinity}'):
            with self.subTest(payload=payload), self.assertRaises(sql_corpus.CorpusError):
                sql_corpus.loads(payload, expected_sessions=['alpha', 'beta'])

    def test_loading_rejects_inconsistent_counts_references_groups_and_records(self):
        original = json.loads(sql_corpus.dumps(self.corpus()))
        changes = [
            (('schema',), 'other'), (('extra',), 1),
            (('sessions', 0, 'identity'), 'beta'), (('sessions', 0, 'closed'), False),
            (('sessions', 0, 'record_count'), 999), (('counts', 'executions'), True),
            (('counts', 'sessions'), 3), (('counts', 'groups'), 0), (('counts', 'occurrences'), 1),
            (('groups', 0, 'occurrences', 0, 0), 'missing'),
            (('groups', 0, 'occurrences', 0, 1), 100), (('groups', 0, 'occurrences', 0, 2), 9),
            (('groups', 0, 'key'), 'forged'), (('groups', 0, 'signature'), None),
            (('groups', 0, 'sql'), 'SELECT changed'), (('groups', 0, 'cursor'), 'named'),
            (('groups', 0, 'sites'), []), (('groups', 0, 'occurrences'), []),
            (('sessions', 0, 'records', 0, 'seq'), 1), (('sessions', 0, 'records', 0, 'seq'), False),
            (('sessions', 0, 'records', 0, 'outcome'), 'pending'),
            (('sessions', 0, 'records', 0, 'error'), 'unexpected'),
            (('sessions', 0, 'records', 0, 'incomplete'), ['capture_error']),
            (('sessions', 0, 'records', 0, 'cursor'), 'unknown'),
            (('sessions', 0, 'records', 0, 'method'), 'copy'),
            (('sessions', 0, 'records', 0, 'form'), 'unknown'),
            (('sessions', 0, 'records', 0, 'bindings'), []),
            (('sessions', 0, 'records', 0, 'sql'), None),
            (('sessions', 0, 'records', 0, 'sites'), []),
            (('sessions', 0, 'records', 0, 'sites', 0, 'path'), '../outside.py'),
            (('sessions', 0, 'records', 0, 'sites', 0, 'path'), '/absolute.py'),
            (('sessions', 0, 'records', 0, 'sites', 0, 'line'), 0),
            (('sessions', 0, 'records', 0, 'bindings', 0, 0, 'supported'), False),
            (('sessions', 0, 'records', 0, 'bindings', 0, 0, 'type'), 'bool'),
            (('sessions', 0, 'records', 0, 'bindings', 0, 0, 'value'), {'type': 'int', 'value': True}),
            (('sessions', 0, 'records', 0, 'bindings', 0, 0, 'value'), {'type': 'module.Unknown', 'value': 1}),
        ]
        for path, value in changes:
            invalid = copy.deepcopy(original)
            target = invalid
            for part in path[:-1]:
                target = target[part]
            target[path[-1]] = value
            with self.subTest(path=path, value=value), self.assertRaises(sql_corpus.CorpusError):
                sql_corpus.loads(json.dumps(invalid), expected_sessions=['alpha', 'beta'])
        for field in ('sessions', 'groups'):
            for changed in (original[field][:-1], original[field] + original[field][:1]):
                invalid = {**original, field: changed}
                with self.subTest(field=field), self.assertRaises(sql_corpus.CorpusError):
                    sql_corpus.loads(json.dumps(invalid), expected_sessions=['alpha', 'beta'])

    def test_serializing_revalidates_modified_objects_and_keeps_sensitive_values_out_of_repr(self):
        corpus = self.corpus()
        self.assertNotIn('literal-a', repr(corpus))
        self.assertNotIn('literal-a', repr(corpus.groups))
        forged = replace(corpus, groups=corpus.groups[:-1])
        with self.assertRaises(sql_corpus.CorpusError):
            sql_corpus.dumps(forged)
        invalid = Binding('made.up.Adapter', None)
        with self.assertRaises(sql_corpus.CorpusError):
            sql_corpus.restore_bindings((invalid,))

    def test_closed_empty_session_is_preserved_but_does_not_claim_a_workload(self):
        with capture(InertConnection()) as session:
            pass
        corpus = sql_corpus.aggregate({'explicit-empty': session}, expected_sessions=['explicit-empty'])
        loaded = sql_corpus.loads(sql_corpus.dumps(corpus), expected_sessions=['explicit-empty'])
        self.assertEqual(loaded.sessions[0].records, ())
        self.assertEqual(loaded.groups, ())


if __name__ == '__main__':
    unittest.main()
