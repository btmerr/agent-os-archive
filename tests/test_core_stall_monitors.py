"""Socket-free integration proof for the scheduled core's four stall monitors."""

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import incidents, log_signals, monitor_registry, system_health
from tests import test_infra_watchdog as watchdog_tests

wd = watchdog_tests.wd


NOW = 1_800_000_000.0


def stamp(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


class CoreStallMonitorsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / 'infra-watchdog'
        self.state.mkdir()
        self.graph = self.root / 'snapshot.sqlite3'
        self.conn = sqlite3.connect(self.graph)
        self.addCleanup(self.conn.close)
        self.conn.executescript('''
            CREATE TABLE missions(mission_id TEXT PRIMARY KEY,state TEXT,updated_at TEXT,blocked_reason TEXT,run_id TEXT);
            CREATE TABLE nodes(id TEXT PRIMARY KEY,type TEXT,payload TEXT,created_at TEXT);
            CREATE TABLE edges(src TEXT,dst TEXT,type TEXT,kind TEXT);
        ''')
        self.sent, self.cleared = [], []
        self.now = NOW
        self.jobs = []
        wd._release_observation_snapshot()
        self.addCleanup(wd._release_observation_snapshot)

    def node(self, identity, kind, payload=None, at=None):
        self.conn.execute('INSERT OR REPLACE INTO nodes VALUES (?,?,?,?)',
                          (identity, kind, json.dumps(payload or {}), stamp(NOW if at is None else at)))
        self.conn.commit()

    def edge(self, src, dst, kind):
        self.conn.execute('INSERT INTO edges VALUES (?,?,?,\'asserted\')', (src, dst, kind))
        self.conn.commit()

    def build(self, identity='b1', state='RUNNING', age=4501, *, reason=None):
        self.node(identity, 'Mission', {'project_id': 'project'})
        self.conn.execute('INSERT OR REPLACE INTO missions VALUES (?,?,?,?,NULL)',
                          (identity, state, stamp(self.now), reason))
        self.conn.commit()
        self.transition(identity, state, self.now - age)

    def transition(self, identity, state, at):
        event = f'{identity}-{state}-{at}'
        self.node(event, 'Event', {'kind': 'workflow.transition', 'state': state, 'at': stamp(at)})
        self.edge(identity, event, 'produced')
        self.conn.execute('UPDATE missions SET state=?,updated_at=? WHERE mission_id=?', (state, stamp(at), identity))
        self.conn.commit()

    def card(self, identity='d1', build='b1', age=601):
        self.node(identity, 'Decision', {'kind': 'approval', 'options': ['approve', 'reject']}, self.now - age)
        if build:
            self.edge(identity, build, 'decides')

    def pager(self, delivered=True, recover=True):
        return wd.Pager(str(self.state), '', now_fn=lambda: self.now,
            send=lambda c, m, p: self.sent.append((c, m)) or delivered,
            recover=lambda c: self.cleared.append(c) or recover)

    def observe(self, *, graph=True, jobs=True, delivered=True, recover=True):
        findings, context = wd.core_stall_findings(str(self.root), str(self.state),
            str(self.graph) if graph else None, self.jobs if jobs else None,
            self.now, self.pager(delivered, recover))
        wd.write_status(str(self.state), findings, {'core_stalls': context}, self.now)
        return findings, context

    def test_strict_thresholds_use_the_existing_active_build_classification(self):
        self.assertEqual(set(wd.STALLED_BUILD_LIMITS), set(wd.ACTIVE_RUNWAY_STATES))
        for state in (*wd.ACTIVE_RUNWAY_STATES, 'MERGED', 'FAILED', 'CANCELLED', 'DRAFT_READY'):
            threshold = 1500 if state == 'REVIEWING' else 4500
            self.build(state, state, threshold)
        self.assertIsNone(self.observe()[0]['stalled_build'])
        self.now += 1
        findings, context = self.observe()
        rows = context['observations']['stalled_build']['findings']
        self.assertEqual({row['state'] for row in rows}, set(wd.ACTIVE_RUNWAY_STATES))
        self.assertTrue(findings['stalled_build'])
        self.assertEqual(self.sent, [], 'elapsed time grants no paging or remediation authority')

    def test_continuous_state_clock_ignores_self_transitions_and_resets_after_leaving(self):
        self.build(state='REVIEWING', age=2000)
        self.transition('b1', 'REVIEWING', NOW - 100)
        self.assertTrue(self.observe()[0]['stalled_build'])
        self.transition('b1', 'RUNNING', NOW - 50)
        self.transition('b1', 'REVIEWING', NOW - 10)
        self.assertIsNone(self.observe()[0]['stalled_build'])
        self.transition('b1', 'MERGED', NOW)
        self.now += 10000
        self.assertIsNone(self.observe()[0]['stalled_build'])

    def test_owner_cards_use_creation_time_and_are_independent_of_build_state(self):
        self.build(state='MERGED', age=9000)
        self.card('old', age=601)
        self.card('boundary', age=600)
        self.card('fresh', age=1)
        self.card('unscoped', build=None)
        self.node('nonactionable', 'Decision', {'options': []}, NOW - 9000)
        self.card('answered')
        self.node('answer', 'Answer', {'choice': 'approve'})
        self.edge('answer', 'answered', 'answers')
        self.card('withdrawn')
        self.node('withdrawal', 'Answer', {'choice': 'withdrawn'})
        self.edge('withdrawal', 'withdrawn', 'answers')
        self.card('superseded')
        self.card('replacement', age=1)
        self.edge('replacement', 'superseded', 'supersedes')
        _, context = self.observe()
        cards = context['observations']['owner_wait']['findings']
        self.assertEqual({row['decision_id'] for row in cards}, {'old', 'unscoped'})
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(any('old' in message for _, message in self.sent))

    def test_stall_and_all_driver_occurrences_share_the_actionable_owner_episode(self):
        self.build(state='REVIEWING', age=2000)
        self.card()
        for at, cause in ((NOW - 10, 'UnexpectedError'), (NOW - 10, 'UnexpectedError')):
            incidents.record(self.root, component='driver_advance', cause=cause, mission_id='b1', now=at)
        findings, context = self.observe()
        self.assertTrue(all(findings[name] for name in ('stalled_build', 'driver_failure', 'owner_wait')))
        self.assertEqual(len(context['driver_failures']), 2)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('d1', self.sent[0][1])
        self.now += 7 * 3600
        self.observe()  # A new Pager instance simulates a watchdog restart.
        self.assertEqual(len(self.sent), 1)
        self.build('b2')
        self.card('d2', 'b2')
        self.observe()
        self.assertEqual(len(self.sent), 2, 'different entities remain independently eligible')

    def test_replacing_an_owner_card_keeps_the_build_notification_episode(self):
        self.build(age=10)
        self.card()
        self.observe()
        self.card('replacement', age=1)
        self.edge('replacement', 'd1', 'supersedes')
        self.observe()
        self.assertEqual(self.cleared, [])
        self.now += 601
        self.observe()
        self.assertEqual(len(self.sent), 1)

    def test_failed_push_retries_and_failed_clear_does_not_forget_accepted_delivery(self):
        self.build()
        self.card()
        self.observe(delivered=False)
        self.observe()
        self.assertEqual(len(self.sent), 2)
        self.node('a1', 'Answer', {'choice': 'approve'})
        self.edge('a1', 'd1', 'answers')
        self.transition('b1', 'MERGED', NOW)
        self.observe(recover=False)
        self.assertEqual(len(self.cleared), 1)
        self.build(state='REVIEWING', age=100)
        self.card('d2')
        self.observe()
        self.assertEqual(len(self.sent), 2, 'an unconfirmed clear cannot rearm accepted delivery')

    def test_verified_recovery_allows_a_new_episode(self):
        self.build()
        self.card()
        self.observe()
        self.node('a1', 'Answer', {'choice': 'approve'})
        self.edge('a1', 'd1', 'answers')
        self.transition('b1', 'MERGED', NOW)
        self.observe(jobs=False)
        self.assertEqual(len(self.cleared), 1, 'an unrelated unavailable source does not hold recovery')
        self.now += 1000
        self.build(age=10)
        self.card('new-card')
        self.observe()
        self.assertEqual(len(self.sent), 2)

    def test_driver_failures_are_retained_until_transition_recovery_without_time_expiry(self):
        self.build(age=200)
        incidents.record(self.root, component='driver_advance', cause='NewError',
                         detail='password="never-print"', mission_id='b1', now=NOW - 10)
        findings, context = self.observe()
        self.assertIn('b1', findings['driver_failure'])
        self.assertNotIn('never-print', findings['driver_failure'])
        self.assertEqual(self.sent, [])
        self.transition('b1', 'RUNNING', NOW + 1)
        self.assertTrue(self.observe()[0]['driver_failure'], 'a self transition is not established recovery')
        self.now += 8 * 3600
        (self.root / 'incidents' / 'spool.jsonl').unlink()
        self.assertEqual(len(self.observe()[1]['driver_failures']), 1, 'rotation or quiet is not recovery')
        self.transition('b1', 'VERIFYING', self.now)
        self.assertIsNone(self.observe()[0]['driver_failure'])

    def test_every_log_record_is_ingested_even_unknown_exceptions_inside_a_traceback(self):
        kernel = SimpleNamespace(status=lambda: {}, read=lambda: [], close=lambda: None)
        monitor = log_signals.LogMonitor(self.root / 'core', clock=lambda: NOW, out=io.StringIO(), kernel=kernel)
        with mock.patch('agentos.incidents.time.time', return_value=NOW):
            monitor.feed('worker', 'Traceback (most recent call last):')
            monitor.feed('worker', '{"exception":"NovelFailure", "driver_advance_failed":"b1", "password":"hidden"}')
            monitor.feed('worker', '{"driver_advance_failed":null}')
        entries = list(incidents._entries(self.root))
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0][2]['mission_id'], 'b1')
        self.assertNotIn('hidden', json.dumps(entries))
        self.assertEqual(len(self.observe()[1]['driver_failures']), 2)

    def test_explicit_recovery_requirement_can_page_but_an_ordinary_failure_cannot(self):
        self.build()
        incidents.record(self.root, component='driver_advance', cause='Oops', mission_id='b1', now=NOW - 10)
        self.observe()
        self.assertEqual(self.sent, [])
        self.transition('b1', 'RECOVERY_REQUIRED', NOW - 5)
        self.observe()
        self.assertEqual(self.sent, [], 'recovery-required state alone can still recover automatically')
        from agentos.storage.pipeline_choices import REQUESTED
        self.conn.execute('UPDATE missions SET blocked_reason=? WHERE mission_id=?', (REQUESTED, 'b1'))
        self.conn.commit()
        self.observe()
        self.assertEqual(len(self.sent), 1)
        self.assertIn('requires personal recovery', self.sent[0][1])

    def test_queued_jobs_measure_current_interval_and_clear_on_start_or_settlement(self):
        kinds = ('reply', 'new_idea', 'plan_queued_idea', 'planning')
        self.jobs = [dict(job_id=kind, kind=kind, status='queued', accepted_at=NOW - 1500,
                          started_at=None, attempt=1) for kind in kinds]
        self.assertIsNone(self.observe()[0]['queued_planning'])
        self.now += 1
        self.assertEqual(len(self.observe()[1]['observations']['queued_planning']['findings']), 4)
        for row, status in zip(self.jobs, ('running', 'done', 'error', 'cancelled')):
            row['status'] = status
        self.assertIsNone(self.observe()[0]['queued_planning'])
        self.jobs = [dict(job_id='retry', kind='reply', status='queued', accepted_at=NOW - 99999,
                          attempt=2, started_at=None, automatic_retries=[dict(attempt=2, retried_at=NOW - 10)])]
        self.assertIsNone(self.observe()[0]['queued_planning'])
        self.now += 1500
        self.assertTrue(self.observe()[0]['queued_planning'])
        self.assertEqual(self.sent, [])

    def test_missing_queue_clock_and_transition_evidence_do_not_report_healthy(self):
        self.build()
        self.conn.execute("DELETE FROM edges WHERE type='produced'")
        self.conn.commit()
        self.jobs = [dict(job_id='retry', kind='reply', status='queued', attempt=2, accepted_at=NOW - 99999)]
        _, context = self.observe()
        for name in ('stalled_build', 'queued_planning'):
            self.assertEqual(context['observations'][name]['status'], 'unavailable')

    def test_retry_without_queue_timestamp_uses_durable_current_attempt_observation(self):
        self.jobs = [dict(job_id='manual', kind='reply', status='queued', attempt=2, accepted_at=NOW - 99999)]
        self.assertEqual(self.observe()[1]['observations']['queued_planning']['status'], 'unavailable')
        self.now += 1501
        self.assertTrue(self.observe()[0]['queued_planning'])
        self.jobs[0]['attempt'] = 3
        self.assertEqual(self.observe()[1]['observations']['queued_planning']['status'], 'unavailable')
        self.jobs[0]['status'] = 'running'
        self.assertIsNone(self.observe()[0]['queued_planning'])

    def test_unavailable_and_stale_observations_preserve_episode_and_evidence(self):
        self.build()
        self.card()
        self.observe()
        findings, context = self.observe(graph=False, jobs=False)
        self.assertTrue(all(findings.values()))
        self.assertEqual(self.cleared, [])
        self.assertEqual(context['observations']['owner_wait']['status'], 'unavailable')
        with mock.patch.object(wd, '_snapshot_observed_at', return_value=NOW - 901):
            self.observe()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.cleared, [])

    def test_tick_publishes_all_four_families_to_status_and_registered_audits(self):
        self.build(state='REVIEWING', age=2000)
        self.card()
        incidents.record(self.root, component='driver_advance', cause='NovelFailure', mission_id='b1', now=NOW - 1)
        self.jobs = [dict(job_id='queued', kind='reply', status='queued', accepted_at=NOW - 1600)]
        control = self.root / 'core'
        control.mkdir()
        monitor = log_signals.LogMonitor(control, clock=lambda: NOW, out=io.StringIO(),
            kernel=SimpleNamespace(status=lambda: {}, read=lambda: [], close=lambda: None))
        with mock.patch('agentos.incidents.time.time', return_value=NOW):
            monitor.feed('worker', '{"driver_advance_failed":"b1","exception":"QueryCanceled"}')
        monitor.flush(NOW, force=True)
        # The supervised marker is normally written by the core supervisor.
        (control / 'watchdog-ready.json').write_text(json.dumps({'pid': wd.os.getpid()}))
        before = self.graph.read_bytes()
        with mock.patch.object(wd, '_planning_jobs', return_value=self.jobs):
            findings = watchdog_tests.VerificationOverrunTest.tick(
                self, str(self.root), str(self.graph), self.sent, self.cleared, now=self.now)
        self.assertEqual(before, self.graph.read_bytes(), 'the watchdog only reads the graph')
        status = json.loads((self.state / 'status.json').read_text())
        rows = {r['id']: r for r in monitor_registry.audit(self.root, now=NOW)['monitors']}
        for family in wd.CORE_STALL_FAMILIES:
            self.assertTrue(findings[family])
            self.assertIn(family, status['context']['core_stalls']['observations'])
            self.assertNotEqual(rows[family]['result'], 'ok')
        self.assertEqual(len([c for c, _ in self.sent if c.startswith('core_action.')]), 1)
        self.assertFalse([c for c, _ in self.sent if c == 'log_signal.write_path_timeout' or c.startswith('incident.')])

    def test_brain_projection_retains_each_family_without_delivery_and_marks_stale_unavailable(self):
        self.build()
        self.observe()
        events = []
        def previous(**kwargs):
            return [n for n in reversed(events) if all(n.payload.get(k) == v
                    for k, v in kwargs['payload_equals'].items())][:1]
        graph = SimpleNamespace(events_with_kind_prefix=previous,
            put_node=lambda kind, payload, provenance: events.append(SimpleNamespace(payload=payload)))
        service = SimpleNamespace(state_root=self.root, graph=graph)
        projection = system_health.retain_core_stall_findings(service, now=NOW)
        self.assertEqual(set(projection), set(wd.CORE_STALL_FAMILIES))
        self.assertTrue(projection['stalled_build']['findings'])
        self.assertEqual(len(events), 4)
        system_health.retain_core_stall_findings(service, now=NOW + 1)
        self.assertEqual(len(events), 4, 'retaining the same finding is durable and idempotent')
        projection = system_health.retain_core_stall_findings(service, now=NOW + 901)
        self.assertTrue(all(row['status'] == 'unavailable' for row in projection.values()))
        self.assertEqual(self.sent, [])

    def test_core_delivery_does_not_count_http_acceptance_as_successful_push(self):
        from contextlib import contextmanager
        @contextmanager
        def outside():
            yield object()
        pager = wd.Pager(str(self.state), 'token', outside=outside)
        with mock.patch.object(pager, '_post_attention', return_value=True) as http, \
                mock.patch('agentos.system_health.deliver_condition', return_value={'card': 'd', 'push': 'pending'}):
            self.assertFalse(pager.page('core_action.test', 'Answer d', once=True))
            http.assert_not_called()
        self.assertEqual(pager._read('core_action.test')[1], 0)
