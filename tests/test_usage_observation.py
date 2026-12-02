"""Hermetic usage refresh and observation contract tests."""

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import UUID

from agentos.storage.database import Scope, StorageError
from agentos.storage.usage_observation import BurnState, INTERVAL, UsageObservations, WINDOWS


MODULE = 'agentos.storage.usage_observation'


class UsageObservationTests(unittest.TestCase):
    def setUp(self):
        self.observations = UsageObservations()
        self.cursor = MagicMock()
        self.connection = SimpleNamespace(cursor=Mock(return_value=nullcontext(self.cursor)))
        self.database = SimpleNamespace(transaction=Mock(return_value=nullcontext(self.connection)))
        self.graph = SimpleNamespace(scope=Scope(UUID(int=1), UUID(int=2)),
                                     project='project', database=self.database)
        self.key = (self.graph.scope, self.graph.project)
        self.monotonic = self.patch('time.monotonic', return_value=100)
        self.patch('time.time', return_value=1_800_000_000)
        self.patch('require_project')
        self.patch('_position', return_value=7)
        self.thread = self.patch('Thread')
        self.thread.return_value.is_alive.return_value = False
        self.row = {'id': 'usage-1', 'created_at': '2027-01-15T08:00:00+00:00',
                    'payload': json.dumps({'kind': 'run.usage', 'engine': 'test',
                                           'tokens': 12, 'cost_usd': 0.25})}

    def patch(self, name, **kwargs):
        patcher = patch(f'{MODULE}.{name}', **kwargs)
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def entry(self):
        self.observations.observe(self.graph, 7)
        return self.observations.entries[self.key]

    def refresh(self, entry, error=None):
        # A failure after the first batch exercises a partially mutated state.
        self.cursor.fetchmany.side_effect = [[self.row], error if error is not None else []]
        self.observations._refresh(self.graph, entry)

    def test_warming_before_any_refresh_result(self):
        result = self.observations.observe(self.graph, 7)
        self.assertEqual(result, {'available': False, 'stale': True, 'value': None,
                                  'state': 'warming', 'error': {'code': 'usage_observation_pending'}})
        self.thread.return_value.start.assert_called_once_with()
        self.database.transaction.assert_not_called()

    def test_failed_first_refresh_records_error_and_resets_partial_state(self):
        entry = self.entry()
        old_state = entry['state']
        error = StorageError('query failed')
        error.code = 'storage.query_failed'
        before = datetime.now(timezone.utc)
        self.refresh(entry, error)
        after = datetime.now(timezone.utc)
        self.assertEqual(entry['error']['code'], 'storage.query_failed')
        stamp = datetime.fromisoformat(entry['error']['at'])
        self.assertEqual(stamp.utcoffset(), timedelta(0))
        self.assertLessEqual(before, stamp)
        self.assertLessEqual(stamp, after)
        self.assertIsInstance(entry['state'], BurnState)
        self.assertIsNot(entry['state'], old_state)
        self.assertEqual(entry['state'].position, 0)
        self.assertEqual(entry['state'].value(), {'engines': {}, 'hosts': {}, 'models': {}})
        self.assertNotIn('report', entry)
        self.assertIsNone(self.observations.connection)
        self.assertEqual(self.observations.observe(self.graph, 7), {
            'available': False, 'stale': True, 'value': None, 'state': 'failed',
            'error': {'code': 'usage_observation_failed', 'detail': 'storage.query_failed'},
        })

    def test_error_code_fallbacks_and_truncation(self):
        coded = StorageError('message should not replace the code')
        coded.code = 'c' * 210
        empty_code = StorageError('fallback message')
        empty_code.code = ''
        for error, expected in ((coded, 'c' * 200), (empty_code, 'fallback message'),
                                (RuntimeError('m' * 210), 'm' * 200),
                                (RuntimeError(), 'RuntimeError')):
            with self.subTest(error=error):
                entry = self.entry()
                self.refresh(entry, error)
                self.assertEqual(entry['error']['code'], expected)

    def test_successful_refresh_is_ready_and_clears_previous_error(self):
        entry = self.entry()
        self.refresh(entry, RuntimeError('temporary failure'))
        self.refresh(entry)
        result = self.observations.observe(self.graph, 7)
        self.assertIsNone(entry.get('error'))
        self.assertEqual(result['state'], 'ready')
        self.assertTrue(result['available'])
        self.assertFalse(result['stale'])
        self.assertIsNone(result['error'])
        self.assertIsNone(result['refresh_error'])
        self.assertEqual(result['source_position'], 7)
        self.assertEqual(result['current_position'], 7)
        self.assertEqual(result['value']['engines']['test']['all_time']['record_count'], 1)
        self.assertEqual(result['value']['engines']['test']['all_time']['observed_tokens'], 12)
        self.assertEqual(result['value']['hosts']['unknown']['all_time']['record_count'], 1)
        self.assertEqual(result['value']['hosts']['unknown']['all_time']['observed_tokens'], 12)

    def test_report_becomes_stale_by_age_or_position(self):
        entry = self.entry()
        self.refresh(entry)
        for age, position, expected in ((INTERVAL - 0.001, 7, 'ready'),
                                         (INTERVAL, 7, 'stale'),
                                         (INTERVAL + 1, 7, 'stale'),
                                         (0, 8, 'stale')):
            with self.subTest(age=age, position=position):
                self.monotonic.return_value = entry['published'] + age
                result = self.observations.observe(self.graph, position)
                self.assertEqual(result['state'], expected)
                self.assertEqual(result['stale'], expected == 'stale')
                self.assertTrue(result['available'])
                self.assertIsNone(result['refresh_error'])

    def test_failed_refresh_preserves_last_good_report(self):
        entry = self.entry()
        self.refresh(entry)
        previous = self.observations.observe(self.graph, 7)
        report = entry['report']
        published = entry['published']
        self.refresh(entry, RuntimeError('refresh unavailable'))
        self.assertIs(entry['report'], report)
        self.assertEqual(entry['published'], published)
        for age, position, expected in ((0, 7, 'ready'), (INTERVAL + 1, 8, 'stale')):
            with self.subTest(state=expected):
                self.monotonic.return_value = published + age
                result = self.observations.observe(self.graph, position)
                self.assertTrue(result['available'])
                self.assertEqual(result['state'], expected)
                self.assertEqual(result['value'], previous['value'])
                self.assertEqual(result['observed_at'], previous['observed_at'])
                self.assertEqual(result['source_position'], previous['source_position'])
                self.assertIsNone(result['error'])
                self.assertEqual(result['refresh_error'], entry['error'])
                self.assertEqual(result['refresh_error']['code'], 'refresh unavailable')

    def test_registered_in_exactly_one_canonical_lane(self):
        manifest = json.loads(Path(__file__).with_name('gate_manifest.json').read_text())
        self.assertEqual(sum(lane.count('test_usage_observation')
                             for lane in manifest['canonical_lanes']), 1)


class BurnStateHostTests(unittest.TestCase):
    """Hermetic per-host aggregation, fallback, and window expiry."""

    NOW = 1_800_000_000.0

    def row(self, row_id, payload, created_at='2027-01-15T08:00:00+00:00'):
        return {'id': row_id, 'created_at': created_at, 'payload': json.dumps(payload)}

    def usage(self, row_id, host=..., **fields):
        payload = {'kind': 'run.usage', 'engine': 'codex', 'tokens': 10,
                   'cost_usd': 1.0, **fields}
        if host is not ...:
            payload['execution_host'] = host
        return self.row(row_id, payload)

    def test_per_host_aggregation_and_unknown_fallback(self):
        state = BurnState()
        state.include(self.usage('r1', 'local'), self.NOW)
        state.include(self.usage('r2', 'jamburgr', tokens=20), self.NOW)
        state.include(self.usage('r3', ' jamburgr ', tokens=30), self.NOW)
        state.include(self.usage('r4'), self.NOW)
        value = state.value()
        self.assertEqual(sorted(value['hosts']), ['jamburgr', 'local', 'unknown'])
        for host, windows in value['hosts'].items():
            self.assertEqual(sorted(windows), ['all_time', 'last_5_hours', 'last_7_days'])
        self.assertEqual(value['hosts']['local']['all_time']['record_count'], 1)
        self.assertEqual(value['hosts']['local']['all_time']['observed_tokens'], 10)
        self.assertEqual(value['hosts']['jamburgr']['all_time']['record_count'], 2)
        self.assertEqual(value['hosts']['jamburgr']['all_time']['observed_tokens'], 50)
        self.assertEqual(value['hosts']['unknown']['all_time']['record_count'], 1)
        # Per-engine results are unchanged by host tracking.
        self.assertEqual(value['engines']['codex']['all_time']['record_count'], 4)
        self.assertEqual(value['engines']['codex']['all_time']['observed_tokens'], 70)
        for window in ('all_time', *WINDOWS):
            for key in ('record_count', 'observed_tokens'):
                self.assertEqual(
                    sum(bucket[window][key] for bucket in value['hosts'].values()),
                    sum(bucket[window][key] for bucket in value['engines'].values()))

    def test_host_deltas_expire_with_each_window(self):
        state = BurnState()
        start = self.NOW
        stamp = datetime.fromtimestamp(start, timezone.utc).isoformat()
        state.include(self.usage('old', 'jamburgr', at=stamp), start)
        for window in WINDOWS:
            self.assertEqual(state.value()['hosts']['jamburgr'][window]['record_count'], 1)
        state.expire(start + 6*3600)
        value = state.value()
        self.assertEqual(value['hosts']['jamburgr']['last_5_hours']['record_count'], 0)
        self.assertEqual(value['hosts']['jamburgr']['last_7_days']['record_count'], 1)
        self.assertEqual(value['hosts']['jamburgr']['all_time']['record_count'], 1)
        self.assertEqual(value['hosts']['jamburgr']['last_5_hours'],
                         value['engines']['codex']['last_5_hours'])
        state.expire(start + 8*24*3600)
        value = state.value()
        self.assertEqual(value['hosts']['jamburgr']['last_7_days']['record_count'], 0)
        self.assertEqual(value['hosts']['jamburgr']['last_7_days'],
                         value['engines']['codex']['last_7_days'])
        self.assertEqual(value['hosts']['jamburgr']['all_time']['record_count'], 1)


class BurnStateModelTests(unittest.TestCase):
    """Hermetic per-model aggregation, fallback, and window expiry."""

    NOW = 1_800_000_000.0

    def row(self, row_id, payload, created_at='2027-01-15T08:00:00+00:00'):
        return {'id': row_id, 'created_at': created_at, 'payload': json.dumps(payload)}

    def usage(self, row_id, model=..., **fields):
        payload = {'kind': 'run.usage', 'engine': 'codex', 'tokens': 10,
                   'cost_usd': 1.0, **fields}
        if model is not ...:
            payload['effective_model'] = model
        return self.row(row_id, payload)

    def test_per_model_aggregation_and_unknown_fallback(self):
        state = BurnState()
        state.include(self.usage('r1', 'gpt-5'), self.NOW)
        state.include(self.usage('r2', 'claude-opus-5', tokens=20), self.NOW)
        state.include(self.usage('r3', ' claude-opus-5 ', tokens=30), self.NOW)
        state.include(self.usage('r4'), self.NOW)
        value = state.value()
        self.assertEqual(sorted(value['models']), ['claude-opus-5', 'gpt-5', 'unknown'])
        for model, windows in value['models'].items():
            self.assertEqual(sorted(windows), ['all_time', 'last_5_hours', 'last_7_days'])
        self.assertEqual(value['models']['gpt-5']['all_time']['record_count'], 1)
        self.assertEqual(value['models']['gpt-5']['all_time']['observed_tokens'], 10)
        self.assertEqual(value['models']['claude-opus-5']['all_time']['record_count'], 2)
        self.assertEqual(value['models']['claude-opus-5']['all_time']['observed_tokens'], 50)
        self.assertEqual(value['models']['unknown']['all_time']['record_count'], 1)
        # Per-engine results are unchanged by model tracking.
        self.assertEqual(value['engines']['codex']['all_time']['record_count'], 4)
        self.assertEqual(value['engines']['codex']['all_time']['observed_tokens'], 70)
        for window in ('all_time', *WINDOWS):
            for key in ('record_count', 'observed_tokens'):
                self.assertEqual(
                    sum(bucket[window][key] for bucket in value['models'].values()),
                    sum(bucket[window][key] for bucket in value['engines'].values()))

    def test_model_deltas_expire_with_each_window(self):
        state = BurnState()
        start = self.NOW
        stamp = datetime.fromtimestamp(start, timezone.utc).isoformat()
        state.include(self.usage('old', 'claude-opus-5', at=stamp), start)
        for window in WINDOWS:
            self.assertEqual(state.value()['models']['claude-opus-5'][window]['record_count'], 1)
        state.expire(start + 6*3600)
        value = state.value()
        self.assertEqual(value['models']['claude-opus-5']['last_5_hours']['record_count'], 0)
        self.assertEqual(value['models']['claude-opus-5']['last_7_days']['record_count'], 1)
        self.assertEqual(value['models']['claude-opus-5']['all_time']['record_count'], 1)
        self.assertEqual(value['models']['claude-opus-5']['last_5_hours'],
                         value['engines']['codex']['last_5_hours'])
        state.expire(start + 8*24*3600)
        value = state.value()
        self.assertEqual(value['models']['claude-opus-5']['last_7_days']['record_count'], 0)
        self.assertEqual(value['models']['claude-opus-5']['last_7_days'],
                         value['engines']['codex']['last_7_days'])
        self.assertEqual(value['models']['claude-opus-5']['all_time']['record_count'], 1)


if __name__ == '__main__':
    unittest.main()
