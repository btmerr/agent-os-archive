"""Brain plane: the drivers run in the ``agentos brain`` child, not in serve."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from agentos import brain_plane
from agentos.brain_driver import after_owner_message
from agentos.brain_plane import (
    WakeFollower, read_heartbeat, read_wake, remote_last, request_wake,
    run_brain, write_heartbeat,
)
from agentos.server import BrainRuntime, _WorkerSupervisor
# Load before any test patches agentos.oracle.jobs.Jobs, so that
# ServiceJobs.close captures the real Jobs.close.
import agentos.storage.service_jobs  # noqa: F401
from support import wait_until
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


class HeartbeatTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_roundtrip_and_stale_reads_as_absent(self):
        last = {"status": "working", "report": "Working.", "at": "t"}
        write_heartbeat(self.root, roles={"operator": last, "assistant": {"status": "idle"}},
                        repo_root="/repo", error=None, pid=7, now=1000.0)
        beat = read_heartbeat(self.root, now=1010.0)
        self.assertEqual(beat["pid"], 7)
        self.assertEqual(beat["roles"]["operator"], last)
        self.assertEqual(beat["repo_root"], "/repo")
        self.assertIsNone(read_heartbeat(self.root, now=1000.0 + brain_plane.HEARTBEAT_FRESH_SECONDS + 1))
        (self.root / brain_plane.HEARTBEAT_FILENAME).write_text("not json")
        self.assertIsNone(read_heartbeat(self.root))

    def test_remote_last_reports_each_liveness_state(self):
        missing = remote_last(self.root, "operator", now=1000.0)
        self.assertEqual(missing["status"], "starting")
        write_heartbeat(self.root, roles={}, repo_root=None, error=None, now=1000.0)
        self.assertEqual(remote_last(self.root, "operator", now=1001.0)["status"], "starting")
        write_heartbeat(self.root, roles={}, repo_root=None, error="brain.owner_required", now=1000.0)
        failed = remote_last(self.root, "operator", now=1001.0)
        self.assertEqual((failed["status"], failed["report"]), ("error", "brain.owner_required"))
        live = {"status": "sensing", "report": "Checking.", "at": "t"}
        write_heartbeat(self.root, roles={"operator": live}, repo_root=None, error=None, now=1000.0)
        self.assertEqual(remote_last(self.root, "operator", now=1001.0), live)
        stale = remote_last(self.root, "operator", now=1100.0)
        self.assertEqual(stale["status"], "error")
        self.assertIn("last heartbeat 100 s ago", stale["report"])


class WakeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_generations_count_per_role_and_repo_root_persists(self):
        self.assertIsNone(read_wake(self.root))
        request_wake(self.root, "operator")
        request_wake(self.root, "operator")
        payload = request_wake(self.root, "assistant", repo_root="/other")
        self.assertEqual(payload["generations"], {"operator": 2, "assistant": 1})
        self.assertEqual(payload["repo_root"], "/other")
        self.assertEqual(request_wake(self.root, None)["repo_root"], "/other")
        self.assertEqual(read_wake(self.root)["generations"], {"operator": 2, "assistant": 1})

    def test_follower_primes_on_existing_generations_then_wakes_and_rebinds(self):
        runtime = mock.Mock(repo_root="/repo")
        runtime.wake_up.return_value = True
        follower = WakeFollower()
        request_wake(self.root, "operator")
        self.assertEqual(follower.apply(runtime, read_wake(self.root)), [])
        runtime.wake_up.assert_not_called()
        request_wake(self.root, "operator")
        self.assertEqual(follower.apply(runtime, read_wake(self.root)), ["operator"])
        runtime.wake_up.assert_called_once_with("operator")
        self.assertEqual(follower.apply(runtime, read_wake(self.root)), [])
        request_wake(self.root, "assistant", repo_root="/other")
        self.assertEqual(follower.apply(runtime, read_wake(self.root)), ["repo_root", "assistant"])
        self.assertEqual(runtime.repo_root, "/other")
        runtime.reconfigure.assert_called_once_with(force=True)
        self.assertEqual(follower.apply(runtime, None), [])


class RunBrainTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.service = mock.Mock(state_root=self.root)

    def _run(self, factory):
        stop = threading.Event()
        thread = threading.Thread(target=run_brain, kwargs=dict(
            service=self.service, stop_event=stop, parent_watch=False,
            heartbeat_interval=0.02, poll_seconds=0.01, runtime_factory=factory))
        thread.start()
        self.addCleanup(lambda: (stop.set(), thread.join(timeout=5)))
        return stop, thread

    def test_drivers_run_here_and_serve_wakes_arrive_through_the_state_root(self):
        runtime = mock.Mock(repo_root="/repo", error=None)
        runtime.operator_driver.last.return_value = {"status": "idle", "report": "ok", "at": "t"}
        runtime.assistant_driver = None
        runtime.wake_up.return_value = True
        close = mock.Mock()
        factory = mock.Mock(return_value=(runtime, close))
        self.service.startup_canaries_ready = False
        from agentos.worker import write_heartbeat as write_worker_heartbeat
        write_worker_heartbeat(self.root, canaries_ready=True, startup_complete=True)
        with mock.patch("agentos.heap_report.apply_gc_posture") as posture, \
                mock.patch("agentos.engine_health.refresh_readiness_canaries") as canaries:
            stop, thread = self._run(factory)
            beat = wait_until(lambda: read_heartbeat(self.root))
            self.assertEqual(beat["roles"], {"operator": {"status": "idle", "report": "ok", "at": "t"}})
            self.assertEqual(beat["repo_root"], "/repo")
            request_wake(self.root, "operator")
            wait_until(lambda: runtime.wake_up.call_args_list or None)
            runtime.wake_up.assert_called_with("operator")
            stop.set()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        factory.assert_called_once_with(self.service)
        posture.assert_called_once_with()
        close.assert_called_once_with()
        runtime.reconfigure.assert_called()
        # Admission readiness mirrors the worker heartbeat, as in serve.
        self.assertTrue(self.service.startup_canaries_ready)
        canaries.assert_called_with(self.service.graph)

    def test_runtime_build_failure_is_reported_and_the_plane_stays_up(self):
        factory = mock.Mock(side_effect=RuntimeError("brain.repository_project_mismatch"))
        with mock.patch("agentos.brain_plane.traceback.print_exc"), \
                mock.patch("agentos.engine_health.refresh_readiness_canaries"):
            stop, thread = self._run(factory)
            beat = wait_until(lambda: read_heartbeat(self.root))
            self.assertIn("brain.repository_project_mismatch", beat["error"])
            self.assertEqual(remote_last(self.root, "operator")["status"], "error")
            self.assertTrue(thread.is_alive())
            stop.set()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())


class BuildRuntimeTest(NativeGraphCase):
    def test_build_runtime_drives_and_close_releases_its_jobs(self):
        from agentos import policy as policy_api
        real_get_bool = policy_api.get_bool
        tmp = str(self.root)
        service = self.make_service()
        build = {"commit": "a" * 40, "tree": "b" * 40, "exact": True}
        with mock.patch("agentos.server.policy_api.get_bool",
                        side_effect=lambda key: False if key == "brain.enabled" else real_get_bool(key)), \
                mock.patch("agentos.server._served_build", return_value=build), \
                mock.patch.dict("os.environ", {brain_plane.ORIGIN_ENV: "http://127.0.0.1:4747",
                                               "AGENTOS_BRAIN_REPO": tmp}):
            runtime, close = brain_plane.build_runtime(service)
        try:
            self.assertTrue(runtime.drive)
            self.assertEqual(runtime.repo_root, str(Path(tmp).resolve()))
            self.assertIsNone(runtime.operator, "the Brain setting is off in this fixture")
            self.assertFalse(runtime.jobs._closed)
        finally:
            close()
        self.assertTrue(runtime.jobs._closed)

    def test_browser_install_failure_leaves_the_brain_driving(self):
        from agentos.storage.project_graph import ProjectGraph
        runtime = mock.Mock(served_build={"exact": True})
        service = mock.Mock(graph=mock.Mock(spec=ProjectGraph))
        with mock.patch("agentos.oracle.jobs.Jobs"), \
                mock.patch("agentos.server.BrainRuntime", return_value=runtime), \
                mock.patch("agentos.server.make_handler", side_effect=RuntimeError("serving_context_mismatch")), \
                mock.patch("agentos.brain_plane.traceback.print_exc") as printed, \
                mock.patch.dict("os.environ", {brain_plane.ORIGIN_ENV: "http://127.0.0.1:4747"}):
            built, close = brain_plane.build_runtime(service)
        self.assertIs(built, runtime)
        printed.assert_called_once_with()
        close()
        runtime.close.assert_called_once_with()


class PlanningRootTest(unittest.TestCase):
    def test_planning_observes_the_recorded_path_here_or_the_enrolled_checkout(self):
        # Ideas queued on the Mac record a Mac path; on the core the host's
        # enrolled checkout of the project stands in (2026-10-13).
        from agentos.storage.queued_planning import planning_root
        with tempfile.TemporaryDirectory() as present:
            self.assertEqual(planning_root(object(), present), present)
            absent = str(Path(present) / "no-such-checkout")
            with mock.patch("agentos.storage.brain_binding.resident_repo_root",
                            return_value="/data/agentos/repositories/1") as resident:
                self.assertEqual(planning_root(object(), absent), "/data/agentos/repositories/1")
            self.assertEqual(resident.call_args.kwargs["preferred"], absent)


class SupervisorPlanesTest(unittest.TestCase):
    def test_spawns_worker_and_brain_children_and_respawns_each(self):
        service = mock.Mock()
        supervisor = _WorkerSupervisor(service, port=4848)
        with mock.patch("agentos.server.subprocess.Popen",
                        side_effect=[mock.Mock(name="worker"), mock.Mock(name="brain")]) as popen:
            supervisor._spawn()
        argv = [call.args[0][-1] for call in popen.call_args_list]
        self.assertEqual(argv, ["worker", "brain"])
        for call in popen.call_args_list:
            self.assertEqual(call.args[0][1:4], ["-B", "-P", "-m"],
                             "children import the installed package, never the cwd checkout")
        self.assertNotIn(brain_plane.ORIGIN_ENV, popen.call_args_list[0].kwargs["env"])
        self.assertEqual(popen.call_args_list[1].kwargs["env"][brain_plane.ORIGIN_ENV], "http://127.0.0.1:4848")
        supervisor._children["brain"].poll.return_value = 1
        supervisor._children["worker"].poll.return_value = None
        service.startup_canaries_ready = True
        with mock.patch.object(supervisor, "_spawn_plane") as respawn, \
                mock.patch.object(supervisor._stop_event, "wait", return_value=False) as wait:
            self.assertTrue(supervisor._respawn_exited())
        respawn.assert_called_once_with("brain")
        wait.assert_called_once_with(_WorkerSupervisor.RESPAWN_BACKOFF_SECONDS[0])
        self.assertTrue(service.startup_canaries_ready, "a brain exit never closes admission")
        supervisor._children["worker"].poll.return_value = 3
        with mock.patch.object(supervisor, "_spawn_plane"), \
                mock.patch.object(supervisor._stop_event, "wait", return_value=True):
            self.assertFalse(supervisor._respawn_exited())
        self.assertFalse(service.startup_canaries_ready)


class ServeRuntimeTest(unittest.TestCase):
    """serve's BrainRuntime keeps both roles for routes and starts no driver."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        runtime = BrainRuntime.__new__(BrainRuntime)
        runtime.__dict__.update(
            service=mock.Mock(state_root=self.root), jobs=mock.Mock(), repo_root="/repo", drive=False,
            served_build={"commit": "a" * 40, "tree": "b" * 40, "exact": True},
            _lock=threading.RLock(), _signature=None, _browser_install=None, _retiring_drivers=[],
            assistant=None, operator=None, assistant_driver=None, operator_driver=None, error=None,
            _configuration=mock.Mock(return_value=(True, "monitor", "codex", "", "", "", "high", 300.0)))
        self.runtime = runtime

    def test_reconfigure_binds_roles_without_drivers(self):
        assistant, operator = mock.Mock(), mock.Mock()
        # A mock service has no native graph to bind; binding has its own tests.
        with mock.patch("agentos.brain.OperatorBrain", side_effect=[assistant, operator]), \
                mock.patch("agentos.storage.brain_binding.bind") as bind, \
                mock.patch("agentos.server.BrainDriver") as driver_cls:
            self.runtime.reconfigure(force=True)
        bind.assert_called_once_with(self.runtime)
        driver_cls.assert_not_called()
        self.assertIs(self.runtime.assistant, assistant)
        self.assertIs(self.runtime.operator, operator)
        self.assertIsNone(self.runtime.operator_driver)
        self.assertIsNone(self.runtime.error)

    def test_liveness_and_wakes_cross_to_the_brain_child(self):
        self.runtime.assistant = self.runtime.operator = mock.Mock()
        self.runtime.reconfigure = mock.Mock()
        self.assertEqual(self.runtime._last("operator")["status"], "starting")
        write_heartbeat(self.root, roles={"operator": {"status": "working", "report": "w", "at": "t"}},
                        repo_root="/repo", error=None)
        self.assertEqual(self.runtime._last("operator")["status"], "working")
        self.assertTrue(self.runtime.wake_up("operator"))
        self.assertEqual(read_wake(self.root)["generations"], {"operator": 1})
        self.assertFalse(self.runtime.wake_up("neither"))
        after_owner_message(self.runtime, None, "assistant", {"classification": "chat"})
        self.assertEqual(read_wake(self.root)["generations"], {"operator": 1, "assistant": 1})
        after_owner_message(self.runtime, None, "operator", {
            "classification": "repository_assignment", "repo_root": "/other", "changed": True})
        self.runtime.reconfigure.assert_called_with(force=True)
        self.assertEqual(read_wake(self.root)["repo_root"], "/other")
        self.assertEqual(read_wake(self.root)["generations"], {"operator": 2, "assistant": 1})

    def test_driving_runtime_never_touches_the_wake_file(self):
        self.runtime.drive = True
        self.runtime.assistant = self.runtime.operator = mock.Mock()
        self.runtime.reconfigure = mock.Mock()
        self.assertIsNone(self.runtime._last("operator"))
        self.assertFalse(self.runtime.wake_up("operator"))
        after_owner_message(self.runtime, None, "operator", {"classification": "chat"})
        self.assertFalse((self.root / brain_plane.WAKE_FILENAME).exists())


if __name__ == "__main__":
    unittest.main()
