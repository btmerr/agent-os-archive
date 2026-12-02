"""History walks run in the supervised reports plane; reads never wait (#1241).

Serve, the worker and the Brain read the last good scoreboard and integrity
reports from files the reports plane writes. These tests prove serve starts
no walk thread, the supervisor stops a walk over its memory cap or time
limit while the last good report stays, a hung walk never delays a report
read, and every report shape carries its age and a stale or failed label.
"""

import functools
import json
import multiprocessing
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from agentos.server import _WorkerSupervisor, _get_scoreboard
from agentos.storage import report_walks, scoreboard_report
from agentos.storage.integrity_background import Observations
from agentos.storage.read_budget import request_read
from agentos.storage.report_walks import ReportFiles, Walker, enforce, install, installed, walk_key
from agentos.storage.scoreboard_report import REFRESH_SECONDS, ScoreboardObservations
from tests.native_case import NativeCase
from tests.support import wait_until

ROOT = Path(__file__).resolve().parents[1]
WALK_THREADS = {"scoreboard-observation", "graph-integrity-observation"}
GOOD = {"totals": {"missions": 7}, "engines": {}}
MiB = 1024 * 1024
FACTORY_GOOD = {"report": "factory-2026-11-06.json", "refresh_mode": "full", "counts": {"nodes": 2}}


def fake_graph(root):
    database = SimpleNamespace(integrity_observations=Observations(),
                               scoreboard_observations=ScoreboardObservations())
    return SimpleNamespace(database=database, state_root=Path(root),
                           scope=SimpleNamespace(workspace=uuid4()), project=uuid4())


# -- disposable synthetic refreshes; each runs in a spawned refresh child ----

def _graphmart_with(refresh_report):
    def write_mart(root, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        return refresh_report(root, path)
    return lambda: SimpleNamespace(refresh_report=write_mart)


def _recorded_refresh_report(root, path):
    from agentos.storage.database import budget_timeouts
    (root / "refresh-call.json").write_text(json.dumps(
        [str(root), str(path), path.exists(), budget_timeouts()[0], os.getpid()]))
    path.write_text("today's mart")
    return {"json": str(root / "analytics" / "factory-2026-11-07.json"),
            "build": {"refresh_mode": "full", "counts": {"nodes": 3}}}


def recording_refresh(root):
    return report_walks._refresh_factory(root, graphmart=_graphmart_with(_recorded_refresh_report))


def failing_refresh(root):
    def refresh_report(_root, path):
        path.write_text("partial mart")
        raise RuntimeError("fixture refresh failed")
    return report_walks._refresh_factory(root, graphmart=_graphmart_with(refresh_report))


def heavy_refresh(root):
    block = b"x" * (320 * MiB)
    return {"pid": os.getpid(), "rss": report_walks.child_rss(os.getpid()), "allocated": len(block)}


def dying_refresh(root):
    os._exit(3)


def stuck_refresh(root, *, size=0):
    """A refresh that writes part of a mart, holds ``size`` bytes and never finishes."""
    def refresh_report(_root, path):
        path.write_text("partial mart")
        held = b"x" * size
        time.sleep(600)
        return held
    return report_walks._refresh_factory(root, graphmart=_graphmart_with(refresh_report))


def process_resources():
    import resource
    return dict(address_space=list(resource.getrlimit(resource.RLIMIT_AS)),
                priority=os.getpriority(os.PRIO_PROCESS, 0),
                oom=Path("/proc/self/oom_score_adj").read_text().strip())


def resources_refresh(root):
    return process_resources()


def fixture_plane(root, workspace, mode):
    """A reports plane process running one factory walk with a synthetic refresh."""
    graph = SimpleNamespace(state_root=Path(root), scope=SimpleNamespace(workspace=workspace))
    if mode == "resources":
        report_walks._limit_resources()
        child = report_walks._factory_walk(graph, refresh=resources_refresh)
        print(json.dumps(dict(plane=process_resources(), child=child)), flush=True)
        return
    refresh = functools.partial(stuck_refresh, size=400 * MiB if mode == "hog" else 0)
    walk = functools.partial(report_walks._factory_walk, refresh=refresh)
    Walker(graph, Path(root) / report_walks.DIRECTORY, walks={"factory": walk}).run("factory")


def running(pid):
    """Whether ``pid`` is a live process; a zombie has finished.

    Without /proc (macOS) ``ps`` reports the state; an empty line means gone.
    """
    if os.path.isdir("/proc"):
        try:
            with open(f"/proc/{pid}/stat") as handle:
                return handle.read().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
        except FileNotFoundError:
            return False
        except OSError:
            pass
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,
                           timeout=5, check=False).stdout.strip()
    return bool(state) and not state.startswith("Z")


def publish(graph, report=GOOD):
    """Publish a last good scoreboard report the way the plane does."""
    walker = Walker(graph, Path(graph.state_root) / report_walks.DIRECTORY,
                    walks={"scoreboard": lambda _graph: report})
    walker.run("scoreboard")
    return walker.files


class ServeStartsNoWalkTest(unittest.TestCase):
    def test_installed_serve_schedules_no_walk_thread_and_spawns_the_reports_plane(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        graph = fake_graph(root)
        self.assertTrue(install(graph))
        self.assertTrue(installed(graph))
        # What serve's supervisor loop calls every poll.
        scoreboard_report.schedule(graph)
        graph.database.integrity_observations.schedule(SimpleNamespace(graph=graph))
        self.assertIsNone(graph.database.scoreboard_observations.thread)
        self.assertIsNone(graph.database.integrity_observations.thread)
        self.assertFalse({thread.name for thread in threading.enumerate()} & WALK_THREADS)
        supervisor = _WorkerSupervisor(SimpleNamespace(graph=graph, state_root=Path(root)),
                                       readiness_probe=object())
        with mock.patch("agentos.server.subprocess.Popen",
                        side_effect=[mock.Mock(), mock.Mock(), mock.Mock()]) as popen:
            supervisor._spawn()
        self.assertEqual([call.args[0][-1] for call in popen.call_args_list],
                         ["worker", "brain", report_walks.MODULE])
        self.assertEqual(popen.call_args_list[2].args[0][1:4], ["-B", "-P", "-m"])

    def test_a_graph_without_a_state_root_keeps_its_own_behavior(self):
        graph = fake_graph("/unused")
        graph.state_root = None
        self.assertFalse(install(graph))
        self.assertFalse(installed(graph))


class WalkLimitsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.graph = fake_graph(self.root)
        self.files = publish(self.graph)
        self.key = walk_key("scoreboard", self.graph)
        self.report_bytes = self.files.report_path("scoreboard", self.key).read_bytes()

    def child(self, code="pass"):
        process = subprocess.Popen(
            [sys.executable, "-c", f"import sys, time\n{code}\nprint('ready', flush=True)\ntime.sleep(60)"],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (process.kill(), process.wait(), process.stdout.close()))
        self.assertEqual(process.stdout.readline().strip(), "ready")
        return process

    def walking(self, process, *, started=None, limit=1800):
        report_walks._write_json(self.root / report_walks.DIRECTORY / "walk.json", dict(
            pid=process.pid, kind="scoreboard", key=self.key,
            started=time.time() if started is None else started, limit_seconds=limit))

    def assert_failed_with_last_good_report(self, code):
        status = json.loads(self.files.status_path("scoreboard", self.key).read_text())
        self.assertEqual((status["state"], status["error"]["code"]), ("failed", code))
        self.assertEqual(self.files.report_path("scoreboard", self.key).read_bytes(), self.report_bytes)
        self.assertFalse((self.root / report_walks.DIRECTORY / "walk.json").exists())
        observations = ScoreboardObservations()
        observations.source = self.files
        report, observed = observations._observe_file(self.graph)
        self.assertEqual(report, GOOD)
        self.assertEqual((observed["state"], observed["error"]["code"]), ("ready", code))

    def test_walk_over_its_memory_cap_is_stopped_and_the_last_good_report_kept(self):
        process = self.child("block = b'x' * (400 * 1024 * 1024)")
        self.walking(process)
        with mock.patch.dict(os.environ, {"AGENTOS_REPORT_WALK_MEMORY_MB": "256"}):
            self.assertGreater(report_walks.child_rss(process.pid), report_walks.memory_cap_bytes())
            self.assertEqual(enforce(self.root, process), "memory_cap")
        self.assertIsNotNone(process.poll())
        self.assert_failed_with_last_good_report("memory_cap")

    def test_walk_past_its_time_limit_is_stopped(self):
        process = self.child()
        self.walking(process, started=time.time() - 10, limit=5)
        self.assertEqual(enforce(self.root, process), "time_limit")
        self.assertIsNotNone(process.poll())
        self.assert_failed_with_last_good_report("time_limit")

    def test_walk_within_its_limits_keeps_running(self):
        process = self.child()
        self.walking(process)
        self.assertIsNone(enforce(self.root, process))
        self.assertIsNone(process.poll())

    def test_failed_walk_keeps_the_last_good_report_and_waits_to_retry(self):
        clock = [1000.0]
        walker = Walker(self.graph, self.files.directory, clock=lambda: clock[0],
                        walks={"scoreboard": mock.Mock(side_effect=RuntimeError("fixture walk failed"))})
        walker.next_at["scoreboard"] = 0
        self.assertTrue(walker.run_due(enabled=lambda kind: True))
        self.assertEqual(walker.next_at["scoreboard"], 1000.0 + report_walks.FAILURE_SECONDS)
        self.assertFalse(walker.run_due(enabled=lambda kind: True))
        self.assert_failed_with_last_good_report("fixture walk failed")


class FactoryWalkTest(unittest.TestCase):
    """The daily graph mart and factory report run in the reports plane (2026-11-07)."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.graph = fake_graph(self.root)

    def test_the_factory_report_is_a_daily_workspace_walk_retried_hourly(self):
        self.assertIn("factory", report_walks.KINDS)
        self.assertEqual(walk_key("factory", self.graph), str(self.graph.scope.workspace))
        self.assertEqual(report_walks.CADENCE_SECONDS["factory"], 24 * 3600)
        self.assertEqual(report_walks.retry_seconds("factory"), 3600)
        self.assertEqual(report_walks.retry_seconds("integrity"), report_walks.FAILURE_SECONDS)
        self.assertTrue(report_walks._enabled("factory"))

    def test_the_walk_rebuilds_the_mart_writes_the_report_and_drops_the_mart(self):
        mart = self.root / "analytics" / "graphmart.sqlite3"
        mart.parent.mkdir()
        mart.write_text("yesterday's mart")
        result = report_walks._factory_walk(self.graph, refresh=recording_refresh)
        root, path, existed, budget, pid = json.loads((self.root / "refresh-call.json").read_text())
        # refresh_report ran in the refresh child, within the job database budget.
        self.assertEqual((root, path, existed, budget), (str(self.root), str(mart), False, "job"))
        self.assertNotEqual(pid, os.getpid())
        self.assertFalse(mart.exists())
        self.assertEqual(result, {"report": "factory-2026-11-07.json", "refresh_mode": "full",
                                  "counts": {"nodes": 3}})

    def test_a_failed_refresh_also_drops_its_mart(self):
        mart = self.root / "analytics" / "graphmart.sqlite3"
        mart.parent.mkdir()
        with self.assertRaisesRegex(report_walks.RefreshFailed, "fixture refresh failed") as raised:
            report_walks._factory_walk(self.graph, refresh=failing_refresh)
        self.assertEqual(raised.exception.code, "fixture refresh failed")
        self.assertFalse(mart.exists())

    def test_the_plane_publishes_the_child_report_and_records_its_failure(self):
        directory = self.root / report_walks.DIRECTORY
        key = walk_key("factory", self.graph)
        files = ReportFiles(directory)
        walk = functools.partial(report_walks._factory_walk, refresh=recording_refresh)
        self.assertTrue(Walker(self.graph, directory, walks={"factory": walk}).run("factory"))
        document, status = files.read("factory", key)
        self.assertEqual(document["report"], {"report": "factory-2026-11-07.json", "refresh_mode": "full",
                                              "counts": {"nodes": 3}})
        self.assertEqual((status["state"], status["error"]), ("ok", None))
        published = files.report_path("factory", key).read_bytes()
        walk = functools.partial(report_walks._factory_walk, refresh=failing_refresh)
        self.assertFalse(Walker(self.graph, directory, walks={"factory": walk}).run("factory"))
        status = report_walks._read_json(files.status_path("factory", key))
        self.assertEqual((status["state"], status["error"]["code"]), ("failed", "fixture refresh failed"))
        self.assertEqual(files.report_path("factory", key).read_bytes(), published)
        self.assertFalse((self.root / "analytics" / "graphmart.sqlite3").exists())
        self.assertFalse((directory / "walk.json").exists())

    def test_a_memory_heavy_refresh_exits_with_its_heap(self):
        baseline = report_walks.child_rss(os.getpid())
        result = report_walks._factory_walk(self.graph, refresh=heavy_refresh)
        after = report_walks.child_rss(os.getpid())
        self.assertNotEqual(result["pid"], os.getpid())
        self.assertGreaterEqual(result["allocated"], 256 * MiB)
        self.assertGreaterEqual(result["rss"], 256 * MiB)
        # The child exited and was reaped: it is no longer a child of this plane.
        with self.assertRaises(ChildProcessError):
            os.waitpid(result["pid"], os.WNOHANG)
        self.assertFalse(running(result["pid"]))
        self.assertEqual(multiprocessing.active_children(), [])
        self.assertLess(after - baseline, 64 * MiB, f"plane RSS {baseline} -> {after}")

    def test_a_refresh_child_that_dies_fails_the_walk_with_its_exit_status(self):
        with self.assertRaises(report_walks.RefreshFailed) as raised:
            report_walks._factory_walk(self.graph, refresh=dying_refresh)
        self.assertEqual(raised.exception.code, "refresh_exit_3")

    def test_the_tool_loads_from_beside_the_package(self):
        self.assertTrue(callable(report_walks._graphmart().refresh_report))

    def test_the_plane_offers_itself_first_to_the_oom_killer(self):
        path = self.root / "oom_score_adj"
        path.write_text("0")
        report_walks._prefer_as_oom_victim(path)
        self.assertEqual(path.read_text(), str(report_walks.OOM_SCORE_ADJ))
        report_walks._prefer_as_oom_victim(self.root / "missing" / "oom_score_adj")

    def test_a_failure_retries_in_an_hour_and_a_success_waits_a_day_across_restarts(self):
        clock = [1000.0]
        outcomes = [RuntimeError("fixture mart failed"), {"report": "factory-2026-11-07.json"}]

        def walk(_graph):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        directory = self.root / report_walks.DIRECTORY
        walker = Walker(self.graph, directory, walks={"factory": walk}, clock=lambda: clock[0])
        self.assertTrue(walker.run_due(enabled=lambda kind: True))
        self.assertEqual(walker.next_at["factory"], 1000.0 + 3600)
        self.assertFalse(walker.run_due(enabled=lambda kind: True))
        clock[0] += 3600
        self.assertTrue(walker.run_due(enabled=lambda kind: True))
        self.assertEqual(walker.next_at["factory"], clock[0] + 24 * 3600)
        restarted = Walker(self.graph, directory, walks={"factory": walk}, clock=lambda: clock[0])
        self.assertEqual(restarted.next_at["factory"], clock[0] + 24 * 3600)


class FactoryRefreshChildTest(unittest.TestCase):
    """A refresh child keeps the plane's limits and never outlives a stopped plane."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.graph = fake_graph(self.root)
        self.key = walk_key("factory", self.graph)
        self.files = ReportFiles(self.root / report_walks.DIRECTORY)
        self.beat = self.files.directory / "walk.json"

    def plane(self, mode, **options):
        process = subprocess.Popen(
            [sys.executable, "-c", "import sys\nfrom tests.test_report_walks import fixture_plane\n"
             "fixture_plane(*sys.argv[1:])", str(self.root), str(self.graph.scope.workspace), mode],
            cwd=ROOT, **options)
        self.addCleanup(lambda: (process.kill(), process.wait()))
        return process

    def refreshing(self, plane, *, rss=0):
        """The plane's refresh child, once the beat names it and it holds ``rss`` bytes."""
        def named():
            pid = (report_walks._read_json(self.beat) or {}).get("refresh_pid")
            return pid if pid and (report_walks.child_rss(pid) or 0) >= rss else None
        pid = wait_until(named, describe="the plane did not start its refresh child")
        self.addCleanup(report_walks._kill, pid)
        self.assertEqual(report_walks.parent_pid(pid), plane.pid)
        self.assertTrue(running(pid))
        return pid

    def runaway(self, mode):
        walk = Walker(self.graph, self.files.directory, walks={"factory": lambda _graph: FACTORY_GOOD})
        self.assertTrue(walk.run("factory"))
        self.report_bytes = self.files.report_path("factory", self.key).read_bytes()
        plane = self.plane(mode, stdout=subprocess.DEVNULL)
        return plane, self.refreshing(plane, rss=400 * MiB if mode == "hog" else 0)

    def assert_both_stopped(self, plane, refresh, code):
        self.assertIsNotNone(plane.poll())
        wait_until(lambda: not running(refresh), describe="the refresh child kept running")
        status = report_walks._read_json(self.files.status_path("factory", self.key))
        self.assertEqual((status["state"], status["error"]["code"]), ("failed", code))
        self.assertEqual(self.files.report_path("factory", self.key).read_bytes(), self.report_bytes)
        self.assertFalse(self.beat.exists())
        self.assertFalse((self.root / "analytics" / "graphmart.sqlite3").exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "address-space limits and OOM preference are Linux")
    def test_the_refresh_child_keeps_the_plane_limits_priority_and_oom_preference(self):
        plane = self.plane("resources", stdout=subprocess.PIPE, text=True)
        out, _ = plane.communicate(timeout=120)
        self.assertEqual(plane.returncode, 0)
        seen = json.loads(out)
        limit = 2 * report_walks.memory_cap_bytes()
        self.assertEqual(seen["plane"]["address_space"], [limit, limit])
        self.assertEqual(seen["plane"]["priority"], min(19, os.getpriority(os.PRIO_PROCESS, 0) + 10))
        self.assertEqual(seen["child"], seen["plane"])

    def test_refresh_child_memory_counts_toward_the_cap_and_both_processes_stop(self):
        plane, refresh = self.runaway("hog")
        with mock.patch.dict(os.environ, {"AGENTOS_REPORT_WALK_MEMORY_MB": "256"}):
            cap = report_walks.memory_cap_bytes()
            plane_rss = report_walks.child_rss(plane.pid)
            self.assertLess(plane_rss, cap, "the plane alone stays under the cap")
            self.assertGreater(plane_rss + report_walks.child_rss(refresh), cap)
            self.assertEqual(enforce(self.root, plane), "memory_cap")
        self.assert_both_stopped(plane, refresh, "memory_cap")

    def test_a_refresh_past_its_time_limit_stops_with_its_plane(self):
        plane, refresh = self.runaway("hang")
        self.assertIsNone(enforce(self.root, plane))
        self.assertTrue(running(refresh))
        late = time.time() + report_walks.TIME_LIMIT_SECONDS["factory"] + 1
        self.assertEqual(enforce(self.root, plane, clock=lambda: late), "time_limit")
        self.assert_both_stopped(plane, refresh, "time_limit")

    def test_enforce_sums_plane_and_refresh_child_memory(self):
        plane = SimpleNamespace(pid=os.getpid(), poll=lambda: None, kill=mock.Mock(), wait=mock.Mock())
        report_walks._write_json(self.beat, dict(pid=plane.pid, kind="factory", key=self.key,
                                                 started=time.time(), limit_seconds=3600, refresh_pid=4242))
        sizes = {plane.pid: 150 * MiB, 4242: 150 * MiB}
        with mock.patch.dict(os.environ, {"AGENTOS_REPORT_WALK_MEMORY_MB": "256"}), \
                mock.patch.object(report_walks, "parent_pid", return_value=plane.pid), \
                mock.patch.object(report_walks, "_kill") as kill:
            self.assertEqual(enforce(self.root, plane, rss=sizes.get), "memory_cap")
        kill.assert_called_once_with(4242)
        plane.kill.assert_called_once_with()

    def test_a_reused_refresh_pid_is_neither_counted_nor_stopped(self):
        plane = SimpleNamespace(pid=os.getpid(), poll=lambda: None, kill=mock.Mock(), wait=mock.Mock())
        report_walks._write_json(self.beat, dict(pid=plane.pid, kind="factory", key=self.key,
                                                 started=time.time(), limit_seconds=3600, refresh_pid=4242))
        sizes = {plane.pid: 150 * MiB, 4242: 150 * MiB}
        with mock.patch.dict(os.environ, {"AGENTOS_REPORT_WALK_MEMORY_MB": "256"}), \
                mock.patch.object(report_walks, "parent_pid", return_value=1), \
                mock.patch.object(report_walks, "_kill") as kill:
            self.assertIsNone(enforce(self.root, plane, rss=sizes.get))
        kill.assert_not_called()

    def test_a_refresh_child_exits_when_its_plane_is_killed(self):
        plane, refresh = self.runaway("hang")
        plane.kill()
        plane.wait()
        wait_until(lambda: not running(refresh), describe="the orphaned refresh child kept running")


class HungWalkNativeTest(NativeCase):
    """A real project graph reads reports while the plane's walk hangs."""

    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.graph.state_root = self.root
        self.graph.put_node("Idea", {"text": "history"}, {"creator": "fixture"})
        self.assertTrue(install(self.graph))
        self.files = ReportFiles(self.root / report_walks.DIRECTORY)
        self.key = walk_key("scoreboard", self.graph)

    def endpoint(self):
        sent = {}
        request = SimpleNamespace(_send_json=lambda body, status=200: sent.update(body=body, status=status))
        service = SimpleNamespace(scoreboard=lambda: scoreboard_report.read(self.graph))
        with request_read():
            started = time.perf_counter()
            _get_scoreboard(request, service, None, None)
            sent["seconds"] = time.perf_counter() - started
        return sent

    def write(self, *, published=None, status=None):
        if published is not None:
            report_walks._write_json(self.files.report_path("scoreboard", self.key), dict(
                kind="scoreboard", key=self.key, observed_at="2026-11-06T00:00:00+00:00",
                published=published, report=GOOD))
        if status is not None:
            report_walks._write_json(self.files.status_path("scoreboard", self.key), status)

    def test_hung_walk_never_blocks_report_reads(self):
        plane = Walker(self.graph, self.files.directory)
        self.assertTrue(plane.run("integrity"), "the real integrity walk publishes")
        publish(self.graph)
        release = threading.Event()
        hung = Walker(self.graph, self.files.directory,
                      walks={"scoreboard": lambda _graph: release.wait(30) and GOOD})
        thread = threading.Thread(target=hung.run, args=("scoreboard",), daemon=True)
        self.addCleanup(thread.join, 30)
        self.addCleanup(release.set)
        thread.start()
        status = self.files.status_path("scoreboard", self.key)
        wait_until(lambda: (report_walks._read_json(status) or {}).get("state") == "running",
                   describe="the hung walk did not start")
        sent = self.endpoint()
        self.assertLess(sent["seconds"], 1.0)
        self.assertEqual(sent["status"], 200)
        self.assertEqual(sent["body"]["totals"], GOOD["totals"])
        self.assertTrue(sent["body"]["observation"]["refreshing"])
        # Only the plane's file remains: this process walked nothing itself.
        self.graph.database.integrity_observations.reports.clear()
        started = time.perf_counter()
        chain = self.graph.integrity_observation()
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertTrue(chain["healthy"])
        self.assertTrue(chain["observation_only"])
        self.assertIsInstance(chain["verified_token"], tuple)
        self.assertFalse({t.name for t in threading.enumerate()} & WALK_THREADS)

    def test_reports_plane_publishes_both_reports_from_the_real_graph(self):
        from agentos.storage.blobs import BlobStore
        self.graph.blobs = BlobStore(self.root / "blobs")
        stop = threading.Event()
        with mock.patch("agentos.storage.runtime.open_graph", return_value=self.graph), \
                mock.patch.object(report_walks, "_limit_resources"), \
                mock.patch.object(self.graph.database, "close"):
            plane = threading.Thread(target=report_walks.run_plane, args=(self.root,),
                                     kwargs={"stop": stop}, daemon=True)
            plane.start()
            self.addCleanup(plane.join, 60)
            self.addCleanup(stop.set)
            wait_until(lambda: all(self.files.report_path(kind, walk_key(kind, self.graph)).exists()
                                   for kind in ("integrity", "scoreboard")),
                       describe="the reports plane did not publish both reports")
            stop.set()
            plane.join(60)
        self.assertFalse(plane.is_alive())
        # This fixture root has no runtime config, so the mart cannot build:
        # the factory walk fails, is recorded, and blocks neither report.
        factory = report_walks._read_json(self.files.status_path("factory", walk_key("factory", self.graph)))
        self.assertEqual(factory["state"], "failed")
        sent = self.endpoint()
        self.assertEqual(sent["status"], 200)
        self.assertEqual(sent["body"]["observation"]["state"], "ready")
        self.assertIn("totals", sent["body"])
        self.graph.database.integrity_observations.reports.clear()
        self.assertTrue(self.graph.integrity_observation()["healthy"])

    def test_report_endpoint_labels_fresh_stale_failed_and_missing(self):
        missing = self.endpoint()
        self.assertEqual((missing["status"], missing["body"]["error"], missing["body"]["detail"]),
                         (503, "scoreboard_pending", "warming"))
        failure = dict(state="failed", started=1.0, finished=2.0, error=dict(code="memory_cap", at="x"))
        self.write(status=failure)
        failed_first = self.endpoint()
        self.assertEqual((failed_first["status"], failed_first["body"]["detail"]), (503, "failed"))
        self.assertEqual(failed_first["body"]["observation"]["error"]["code"], "memory_cap")
        self.write(published=time.time(), status=dict(state="ok", started=1.0, finished=2.0, error=None))
        fresh = self.endpoint()["body"]
        self.assertEqual(fresh["totals"], GOOD["totals"])
        self.assertEqual((fresh["observation"]["state"], fresh["observation"]["stale"],
                          fresh["observation"]["error"]), ("ready", False, None))
        self.assertLess(fresh["observation"]["age_seconds"], 60)
        self.write(published=time.time() - 2 * REFRESH_SECONDS - 1)
        stale = self.endpoint()["body"]["observation"]
        self.assertTrue(stale["stale"])
        self.assertGreater(stale["age_seconds"], 2 * REFRESH_SECONDS)
        self.write(published=time.time(), status=failure)
        failed_later = self.endpoint()["body"]
        self.assertEqual(failed_later["totals"], GOOD["totals"])
        self.assertEqual(failed_later["observation"]["error"]["code"], "memory_cap")


class ScoreboardWebLabelsTest(unittest.TestCase):
    """The web panel labels stale and failed reports and never shows zeros for missing data."""

    FUNCTION = re.search(r"async function renderScoreboard\(\) \{.*?\n\}",
                         (ROOT / "agentos/web/app.js").read_text(), re.S).group(0)

    def render(self, *, report=None, error=None):
        harness = (
            "const target = {children: [], innerHTML: '', isConnected: false};\n"
            "const $ = () => target;\n"
            "const esc = (value) => String(value ?? '');\n"
            "const shadowPanel = () => ''; const renderAutonomy = () => '';\n"
            "const renderInterruptions = () => '';\n"
            "let scoreboardRetry;\n"
            f"const api = async () => {{ if ({json.dumps(error)}) throw new Error({json.dumps(error)});"
            f" return {json.dumps(report)}; }};\n"
            + self.FUNCTION + "\n"
            "renderScoreboard().then(() => { clearTimeout(scoreboardRetry);"
            " process.stdout.write(target.innerHTML); });\n")
        return subprocess.run(["node", "-e", harness], check=True, text=True,
                              capture_output=True).stdout

    def observed(self, **observation):
        return self.render(report={"engines": {}, "observation": {
            "state": "ready", "age_seconds": 30, "refreshing": False, "stale": False,
            "error": None, **observation}})

    def test_fresh_stale_failed_and_missing(self):
        fresh = self.observed()
        self.assertIn("Updated just now", fresh)
        self.assertNotIn("stale", fresh)
        self.assertNotIn("failed", fresh)
        self.assertIn("· stale", self.observed(age_seconds=1300, stale=True))
        self.assertIn("· last refresh failed", self.observed(error={"code": "memory_cap"}))
        warming = self.render(error="scoreboard_pending warming")
        self.assertIn("Preparing the scoreboard", warming)
        failed = self.render(error="scoreboard_pending failed")
        self.assertIn("refresh failed", failed)
        for missing in (warming, failed):
            self.assertNotIn("No missions scored", missing)


if __name__ == "__main__":
    unittest.main()
