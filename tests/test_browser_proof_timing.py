"""Timing evidence of the browser release proof, over disposable child processes.

The children run the real _child entry point against plain unittest.TestCase
fixture suites, so no Chromium, PostgreSQL or psycopg is involved.
"""

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

from tools import postgres_browser_sessions_proof as proof
# Loaded up front so _run_children's own import does not spend a 1 s deadline.
from tools import release_gate  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
CASE_KEYS = {'test_id', 'status', 'elapsed_seconds', 'setup_seconds', 'cleanup_seconds', 'cpu_seconds',
             'load_average'}
PHASE_KEYS = {'started_at', 'import_seconds', 'qualification_seconds', 'class_setup_seconds'}
SUITE = '''
import os, time, unittest

class {cls}(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        time.sleep(.1)

    def setUp(self):
        time.sleep(.05)
        self.addCleanup(time.sleep, .05)
{tests}
'''
TEST = '''
    def test_{name}(self):
        if os.environ['TIMING_MODE'] == 'deadline':
            time.sleep(60)
'''
CHILD = '''
import contextlib, json, os, signal, sys, types
from pathlib import Path
sys.path[:0] = [{root!r}, {fixtures!r}]
# The fixture suites never use the native cluster helpers.
sys.modules['tests.native_case'] = types.ModuleType('tests.native_case')
name, folder, os.environ['TIMING_MODE'] = sys.argv[1:]
if os.environ['TIMING_MODE'] == 'deadline':
    # A 1 s deadline must land inside the first case, but importing the real
    # gate and capture modules alone takes about that long on a busy host.
    def interrupt(signum, _frame):
        raise KeyboardInterrupt(signum)
    @contextlib.contextmanager
    def cancellation_signals():
        signal.signal(signal.SIGTERM, interrupt)
        yield
    sys.modules['tools.release_gate'] = types.SimpleNamespace(cancellation_signals=cancellation_signals)
    sys.modules['agentos.visual_capture'] = types.SimpleNamespace(_chromium_executable=None)
from tools import postgres_browser_sessions_proof as proof
proof.SUITES = {{'brain': 'timing_brain', 'host': 'timing_host'}}
try:
    raise SystemExit(proof._child(name, Path(folder), None))
finally:
    heavy = [module for module in ('psycopg', 'playwright') if module in sys.modules]
    (Path(folder) / 'heavy-imports.json').write_text(json.dumps(heavy))
'''


class ChildTimingTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.output = self.root / 'evidence'; self.output.mkdir()
        fixtures = self.root / 'fixtures'; fixtures.mkdir()
        (fixtures / 'timing_brain.py').write_text(SUITE.format(
            cls='BrainBrowserNativeTest', tests=TEST.format(name='first') + TEST.format(name='second')))
        (fixtures / 'timing_host.py').write_text(SUITE.format(
            cls='BrowserSessionNativeTest', tests=TEST.format(name='host')))
        browser = self.root / 'chromium-1' / 'chrome'; browser.parent.mkdir(); browser.write_text('fixture')
        self.binding = {'candidate': 'fixture-candidate', 'tree': 'fixture-tree',
                        'harness_sha256': proof.digest(proof.__file__), 'browser_executable': str(browser),
                        'browser_sha256': proof.digest(browser)}
        self.script = self.root / 'child.py'
        self.script.write_text(CHILD.format(root=str(ROOT), fixtures=str(fixtures)))

    def run_children(self, mode, seconds):
        with mock.patch.object(proof, '_suite_command', side_effect=lambda name, output, _binaries:
                [sys.executable, '-B', str(self.script), name, str(output), mode]):
            children, interrupted = proof._run_children(self.output, self.binding, None, time.monotonic() + seconds)
        report = {}
        proof._aggregate(report, children, interrupted)
        for child in report['children']:
            path = self.output / child['suite'] / 'heavy-imports.json'
            if mode == 'deadline' and not path.exists():
                continue
            heavy = path.read_text()
            self.assertEqual(heavy, '[]', 'fixture children must not import psycopg or playwright')
        return report

    def assert_samples(self, report):
        self.assertTrue(report['samples'])
        self.assertLessEqual(len(report['samples']), proof.MAX_SAMPLES)
        for sample in report['samples']:
            self.assertEqual(set(sample), {'elapsed_seconds', 'load_average', 'active'})
            self.assertEqual(set(sample['active']), {'brain', 'host'})
        self.assertEqual(set(report['host']), {'cpu_count', 'platform', 'load_average_start'})
        self.assertEqual(report['host']['cpu_count'], os.cpu_count())
        self.assertEqual(report['host']['platform'], sys.platform)

    def test_passing_children_record_phases_and_case_timings(self):
        report = self.run_children('pass', 60)
        self.assertTrue(report['passed'], report)
        self.assertEqual(report['cases'], 3)
        for child in report['children']:
            phases = child['phases']
            self.assertEqual(set(phases), PHASE_KEYS)
            self.assertLess(abs(time.time() - phases['started_at']), 60)
            self.assertGreaterEqual(phases['import_seconds'], 0)
            self.assertGreaterEqual(phases['qualification_seconds'], 0)
            self.assertGreaterEqual(phases['class_setup_seconds'], .1)
            on_disk = json.loads((self.output / child['suite'] / 'report.json').read_text())
            self.assertEqual(on_disk['phases'], phases)
        self.assertEqual(len(report['case_timings']), 3)
        for row in report['case_timings']:
            self.assertEqual(set(row), CASE_KEYS)
            self.assertEqual(row['status'], 'passed')
            self.assertGreaterEqual(row['setup_seconds'], .05)
            self.assertGreaterEqual(row['cleanup_seconds'], .05)
            self.assertGreaterEqual(row['elapsed_seconds'], row['setup_seconds'])
            self.assertGreaterEqual(row['cpu_seconds'], 0)
            self.assertTrue(row['load_average'] is None or row['load_average'] >= 0)
        self.assert_samples(report)

    def test_deadline_keeps_interrupted_rows_and_samples(self):
        report = self.run_children('deadline', 1)
        self.assertTrue(report['interrupted'])
        self.assertFalse(report['passed'])
        for child in report['children']:
            self.assertTrue(child['process_reaped'], child)
            self.assertTrue(child['cleanup_complete'], child)
            self.assertNotEqual(child['exit_code'], 0)
            self.assertEqual(set(child['phases']), PHASE_KEYS)
            row = child['case_timings'][0]
            self.assertEqual(set(row), CASE_KEYS)
            self.assertEqual(row['status'], 'interrupted')
            self.assertGreaterEqual(row['setup_seconds'], .05)
            # The interrupted case's cleanup runs after the row closes and is still counted.
            self.assertGreaterEqual(row['cleanup_seconds'], .05)
        self.assert_samples(report)
        self.assertLess(report['samples'][0]['elapsed_seconds'], proof.SAMPLE_SECONDS)


class SampleBoundsTest(unittest.TestCase):
    def test_budget_and_sampling_constants(self):
        self.assertEqual(proof.SECONDS, 300)
        self.assertEqual(proof.SAMPLE_SECONDS, 5)
        self.assertEqual(proof.MAX_SAMPLES, 64)

    def test_samples_keep_cadence_cap_and_read_active_tests(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'brain').mkdir()
        (root / 'brain' / 'report.json').write_text(json.dumps({'active_test': 'fixture.Case.test_first'}))
        (root / 'host').mkdir()
        (root / 'host' / 'report.json').write_text('{partial')
        ticks = iter(range(10_000))
        sample = proof._Sampler(root, clock=lambda: float(next(ticks)))
        for _ in range(1_000):
            sample({'brain': None, 'host': None})
        samples = sample.samples
        self.assertEqual(len(samples), proof.MAX_SAMPLES)
        gaps = [later['elapsed_seconds'] - earlier['elapsed_seconds'] for earlier, later in zip(samples, samples[1:])]
        self.assertTrue(all(gap >= proof.SAMPLE_SECONDS for gap in gaps), gaps)
        self.assertEqual(samples[0]['active'], {'brain': 'fixture.Case.test_first', 'host': None})

    def test_full_report_with_fifteen_cases_and_all_samples_stays_small(self):
        identity = 'tests.test_brain_browser_native.BrainBrowserNativeTest.test_resident_journey_{}'
        rows = [{'test_id': identity.format(index), 'status': 'passed', 'elapsed_seconds': 123.456,
                 'setup_seconds': 12.345, 'cleanup_seconds': 1.234, 'cpu_seconds': 45.678,
                 'load_average': 3.21} for index in range(15)]
        phases = {'started_at': time.time(), 'import_seconds': 1.234, 'qualification_seconds': 2.345,
                  'class_setup_seconds': 3.456}
        children = proof._ChildResults(
            {'suite': name, 'passed': True, 'cases': len(group), 'test_ids': [row['test_id'] for row in group],
             'case_timings': group, 'phases': phases, 'active_test': None}
            for name, group in (('brain', rows[:4]), ('host', rows[4:])))
        children.host = {'cpu_count': 8, 'platform': 'darwin', 'load_average_start': 1.5}
        children.samples = [{'elapsed_seconds': index * 5.0, 'load_average': 4.56,
                             'active': {'brain': identity.format(index % 4), 'host': identity.format(index % 11)}}
                            for index in range(proof.MAX_SAMPLES)]
        report = {'schema': 'agentos.browser-sessions-proof.v1'}
        proof._aggregate(report, children, False)
        self.assertEqual(len(report['case_timings']), 15)
        self.assertEqual(len(report['samples']), 64)
        self.assertEqual(report['host'], children.host)
        self.assertLess(len((json.dumps(report, indent=2) + '\n').encode()), 65536)


if __name__ == '__main__':
    unittest.main()
