"""Heap report threshold, 30-minute floor, and one-shot GC posture."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos import heap_report
from agentos.heap_report import (
    EVENT_KIND, REPORT_FILENAME, HeapMonitor, apply_gc_posture, arm_gc_posture,
    known_cache_sizes, reset_gc_posture_for_tests,
)

MB = 1024 * 1024


class FakeTracer:
    def __init__(self):
        self.tracing = False
        self.starts = 0

    def is_tracing(self):
        return self.tracing

    def start(self):
        self.tracing = True
        self.starts += 1

    def stop(self):
        self.tracing = False

    def get_traced_memory(self):
        return (12 * MB, 20 * MB)

    def take_snapshot(self):
        stats = [SimpleNamespace(traceback=[SimpleNamespace(filename=f"f{index}.py", lineno=index)],
                                 size=(100 - index) * MB, count=index + 1) for index in range(40)]
        return SimpleNamespace(statistics=lambda key: stats)


class FakeGraph:
    def __init__(self):
        self.events = []

    def put_node(self, kind, payload, provenance):
        self.events.append((kind, payload, provenance))
        return SimpleNamespace(id="event-1")


class HeapMonitorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = [0.0]
        self.rss = [100 * MB]
        self.tracer = FakeTracer()
        self.graph = FakeGraph()
        self.monitor = HeapMonitor(
            self.root, self.graph, role="serve", threshold_mb=1500,
            rss_reader=lambda: self.rss[0], clock=lambda: self.now[0], wall=lambda: 1_700_000_000.0,
            tracer=self.tracer, caches=lambda: {"work_observations": {"versions": 2}},
            floor_seconds=1800.0, warm_seconds=60.0, sample_seconds=30.0)

    def tick(self, at, rss=None):
        self.now[0] = at
        if rss is not None:
            self.rss[0] = rss
        return self.monitor.tick()

    def report_path(self):
        return self.root / "logs" / REPORT_FILENAME

    def test_below_threshold_never_traces_or_writes(self):
        for at in (0, 30, 60, 3600):
            self.assertIsNone(self.tick(at))
        self.assertFalse(self.tracer.tracing)
        self.assertFalse(self.report_path().exists())
        self.assertEqual(self.graph.events, [])

    def test_crossing_warms_tracemalloc_then_writes_one_report_per_floor(self):
        self.assertIsNone(self.tick(0, rss=1600 * MB), "the first sample only starts tracing")
        self.assertTrue(self.tracer.tracing)
        self.assertIsNone(self.tick(10), "samples are rate limited")
        self.assertIsNone(self.tick(30), "still inside the warm window")
        report = self.tick(60)
        self.assertIsNotNone(report)
        self.assertFalse(self.tracer.tracing, "tracing stops once the report is written")
        written = json.loads(self.report_path().read_text())
        self.assertEqual(written["schema"], "agentos.heap-report.v1")
        self.assertEqual(written["rss_bytes"], 1600 * MB)
        self.assertEqual(written["threshold_bytes"], 1500 * MB)
        self.assertEqual(len(written["tracemalloc"]["top"]), 30)
        self.assertEqual(written["tracemalloc"]["top"][0], {"file": "f0.py", "line": 0, "size_bytes": 100 * MB, "count": 1})
        self.assertEqual(written["caches"], {"work_observations": {"versions": 2}})
        self.assertIn("names", written["threads"])
        self.assertEqual(len(self.graph.events), 1)
        kind, payload, provenance = self.graph.events[0]
        self.assertEqual((kind, payload["kind"], payload["rss_mb"], payload["role"]), ("Event", EVENT_KIND, 1600, "serve"))
        self.assertEqual(len(payload["top"]), 5)
        self.assertEqual(provenance, {"creator": "agentos"})
        # Still over the threshold: nothing until the 30-minute floor passes.
        for at in (90, 600, 1800):
            self.assertIsNone(self.tick(at))
        self.assertFalse(self.tracer.tracing)
        self.assertIsNone(self.tick(60 + 1800), "the floor passed; tracing restarts")
        self.assertTrue(self.tracer.tracing)
        self.assertIsNone(self.tick(60 + 1800 + 30))
        self.assertIsNotNone(self.tick(60 + 1800 + 60))
        self.assertEqual(len(self.graph.events), 2)
        self.assertEqual(self.tracer.starts, 2)

    def test_dropping_below_threshold_stops_tracing_without_a_report(self):
        self.assertIsNone(self.tick(0, rss=1600 * MB))
        self.assertTrue(self.tracer.tracing)
        self.assertIsNone(self.tick(30, rss=900 * MB))
        self.assertFalse(self.tracer.tracing)
        self.assertFalse(self.report_path().exists())

    def test_graph_failure_keeps_the_file_report(self):
        self.graph.put_node = mock.Mock(side_effect=RuntimeError("storage down"))
        self.tick(0, rss=1600 * MB)
        self.assertIsNotNone(self.tick(60))
        self.assertTrue(self.report_path().exists())

    def test_exit_ceiling_writes_a_report_and_exits_for_the_supervisor(self):
        exits = []
        monitor = HeapMonitor(
            self.root, self.graph, role="serve", threshold_mb=1500, exit_mb=6144,
            rss_reader=lambda: self.rss[0], clock=lambda: self.now[0], wall=lambda: 1_700_000_000.0,
            tracer=self.tracer, caches=lambda: {}, exiter=exits.append, sample_seconds=30.0)
        self.rss[0] = 6000 * MB
        self.now[0] += 31
        monitor.tick()
        self.assertEqual(exits, [], "below the ceiling the process keeps running")
        self.rss[0] = 6200 * MB
        self.now[0] += 31
        monitor.tick()
        self.assertEqual(exits, [3])
        report = json.loads((self.root / "logs" / heap_report.REPORT_FILENAME).read_text())
        self.assertEqual(report["rss_bytes"], 6200 * MB)
        self.assertEqual(report["tracemalloc"]["window_seconds"], 31.0)
        self.assertEqual(self.tracer.starts, 1)

    def test_ceiling_watch_exits_while_the_plane_loop_is_blocked(self):
        # 2026-11-14: tick() sat behind blocked database reads in the Brain's
        # heartbeat loop, so only the OOM killer stopped it at 4.4 GB.
        exited = threading.Event()
        monitor = HeapMonitor(
            self.root, self.graph, role="brain", threshold_mb=1500, exit_mb=3072,
            rss_reader=lambda: self.rss[0], clock=lambda: self.now[0], wall=lambda: 1_700_000_000.0,
            tracer=self.tracer, caches=mock.Mock(side_effect=AssertionError("caches read")),
            exiter=lambda code: exited.set())
        stop = threading.Event()
        self.addCleanup(stop.set)
        self.rss[0] = 2000 * MB
        thread = monitor.watch_ceiling(stop, interval=0.01)
        self.assertTrue(thread.daemon)
        self.assertFalse(exited.wait(0.1), "below the ceiling the process keeps running")
        self.rss[0] = 4400 * MB  # tick() is never called
        self.assertTrue(exited.wait(5))
        report = json.loads((self.root / "logs" / heap_report.REPORT_FILENAME).read_text())
        self.assertEqual((report["role"], report["rss_bytes"]), ("brain", 4400 * MB))
        # The light exit skips the object walk, cache read and graph write.
        self.assertTrue(report["light"])
        self.assertNotIn("tracemalloc", report)
        self.assertEqual(self.graph.events if hasattr(self.graph, "events") else [], [])
        stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_cold_exit_ceiling_has_no_known_tracing_window(self):
        self.monitor.exit_mb = 6144
        self.monitor.exiter = mock.Mock(side_effect=SystemExit(3))
        for tracing in (False, True):
            with self.subTest(already_tracing=tracing):
                self.tracer.tracing = tracing
                with self.assertRaises(SystemExit) as exited:
                    self.tick(self.now[0] + 31, rss=6200 * MB)
                self.assertEqual(exited.exception.code, 3)
                report = json.loads(self.report_path().read_text())
                self.assertEqual(report["tracemalloc"]["window_seconds"], 0.0)
                self.assertIsNone(self.monitor._tracing_since)
        self.assertEqual(self.monitor.exiter.call_args_list, [mock.call(3), mock.call(3)])

    def test_exit_ceiling_exits_even_when_tracing_or_reporting_fails(self):
        self.monitor.exit_mb = 6144
        self.monitor.exiter = mock.Mock(side_effect=SystemExit(3))
        for target, method in ((self.tracer, "start"), (self.tracer, "take_snapshot"),
                               (self.monitor, "_report")):
            with self.subTest(method=method):
                self.tracer.tracing = False
                with mock.patch.object(target, method, side_effect=RuntimeError("failed")):
                    with self.assertRaises(SystemExit) as exited:
                        self.tick(self.now[0] + 31, rss=6200 * MB)
                self.assertEqual(exited.exception.code, 3)
        self.assertEqual(self.monitor.exiter.call_args_list, [mock.call(3)] * 3)

    def test_exit_ceiling_defaults_to_off(self):
        exits = []
        monitor = HeapMonitor(self.root, None, role="worker", rss_reader=lambda: 50_000 * MB,
                              tracer=self.tracer, exiter=exits.append, threshold_mb=1500)
        with mock.patch("agentos.policy.get_int", return_value=0):
            self.assertEqual(monitor.exit_bytes(), 0)
            monitor.tick()
        self.assertEqual(exits, [])

    def test_policy_threshold_is_the_default(self):
        monitor = HeapMonitor(self.root, None, role="worker", rss_reader=lambda: 100 * MB, tracer=self.tracer)
        with mock.patch("agentos.policy.get_int", return_value=1500) as get_int:
            self.assertEqual(monitor.threshold_bytes(), 1500 * MB)
        get_int.assert_called_once_with(heap_report.POLICY_KEY)

    def test_known_cache_sizes_reads_the_resident_caches(self):
        work = SimpleNamespace(entries={("s", "p"): {"versions": {"v1": (["a", "b"], [], 2, None)}}})
        database = SimpleNamespace(work_observations=work, usage_observations=SimpleNamespace(entries={1: 1}),
                                   scoreboard_observations=SimpleNamespace(entries={}))
        service = SimpleNamespace(graph=SimpleNamespace(database=database), _mission_show_cache={"m": 1})
        sizes = known_cache_sizes(service)
        self.assertEqual(sizes["work_observations"], {"projects": 1, "versions": 1, "records": 2})
        self.assertEqual(sizes["usage_observations"], {"entries": 1})
        self.assertEqual(sizes["mission_show_cache"], {"entries": 1})
        self.assertIn("flight_recorders", sizes)


class GcPostureTest(unittest.TestCase):
    def setUp(self):
        reset_gc_posture_for_tests()
        self.addCleanup(reset_gc_posture_for_tests)

    def test_unarmed_process_keeps_default_gc(self):
        with mock.patch("agentos.heap_report.gc") as gc_mod:
            self.assertEqual(apply_gc_posture(), {"applied": False, "reason": "not_armed"})
        gc_mod.freeze.assert_not_called()
        gc_mod.set_threshold.assert_not_called()

    def test_armed_process_freezes_once_and_raises_generation_two(self):
        arm_gc_posture()
        with mock.patch("agentos.heap_report.gc") as gc_mod:
            gc_mod.get_threshold.side_effect = [(2000, 10, 10), (2000, 10, 100)]
            gc_mod.get_freeze_count.return_value = 4321
            first = apply_gc_posture()
            second = apply_gc_posture()
        gc_mod.collect.assert_called_once_with()
        gc_mod.freeze.assert_called_once_with()
        gc_mod.set_threshold.assert_called_once_with(2000, 10, 100)
        self.assertEqual(first, {"applied": True, "frozen": 4321, "threshold_before": [2000, 10, 10],
                                 "threshold_after": [2000, 10, 100]})
        self.assertEqual(second, {**first, "repeated": True})

    def test_generation_two_of_zero_is_left_alone(self):
        arm_gc_posture()
        with mock.patch("agentos.heap_report.gc") as gc_mod:
            gc_mod.get_threshold.side_effect = [(2000, 10, 0), (2000, 10, 0)]
            gc_mod.get_freeze_count.return_value = 1
            apply_gc_posture()
        gc_mod.set_threshold.assert_called_once_with(2000, 10, 0)


if __name__ == "__main__":
    unittest.main()
