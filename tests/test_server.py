"""HTTP surface: CSRF double-submit, Tailscale identity, GET-never-mutates."""

import hashlib
import gc
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse

try:
    from support import load_scaled, wait_until
except ImportError:  # imported as tests.test_server by some gates
    from tests.support import load_scaled, wait_until
import urllib.request
import warnings
from contextlib import ExitStack
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agentos import attention
from agentos import policy as policy_api
from agentos.cooccurrence import schedule_rebuild, shutdown_rebuild
from agentos.oracle.transport import OracleError
from agentos.workflow import WorkflowError
from agentos.server import (
    TS_LOGIN_HEADER, Driver, Jobs, _served_build, make_handler, policy_identity,
    readiness_projection, serve,
)
from agentos.service import MissionService, ServiceError
from agentos.principals import LEGACY_PRINCIPAL_ID
from agentos.storage.bearer import CredentialAdmin
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.push_registry import PushRegistry
from agentos.storage.runtime import http_authority
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_jobs import ServiceJobs
# Import before ServeCompositionTest patches threading.Thread: a module first
# imported under that patch keeps the Mock as its Thread for the process, and
# its background observation then never runs for the native server tests.
import agentos.storage.integrity_background  # noqa: F401
import agentos.storage.planning_probes  # noqa: F401
import agentos.storage.report_walks  # noqa: F401
import agentos.storage.scoreboard_report  # noqa: F401
import agentos.storage.usage_observation  # noqa: F401
import agentos.storage.work_observation  # noqa: F401
from tests.factories import NativeGraphCase, make_service
from tests.native_case import NativeCase
from tools.postgres_rehearsal import scoped_identity

try:
    from tests.test_service_loop import (
        APPROVE_REVIEW, StubEngine, StubOracle, _git, proposal)
except ModuleNotFoundError:  # unittest discovery adds tests/ to sys.path
    from test_service_loop import APPROVE_REVIEW, StubEngine, StubOracle, _git, proposal

RENDERED_MESSAGE = "planning the greeting change"
RAW_STREAM_FIELD = "raw_secret"
BROWSER_LOGIN = "brian@github"


class ServeCompositionTest(unittest.TestCase):
    def setUp(self):
        # These tests serve a mock service; installing the native browser
        # runtime needs a real native graph, so the install step is stubbed.
        patcher = mock.patch("agentos.browser_http.install_serving_runtime")
        self.install_browser_runtime = patcher.start()
        self.addCleanup(patcher.stop)

    def test_startup_error_is_reported_before_joining_background_workers(self):
        import io
        from contextlib import ExitStack, redirect_stderr

        service = mock.Mock(state_root=Path('state'))
        output = io.StringIO()
        with ExitStack() as stack:
            for name in ('BackupScheduler', '_WorkerSupervisor', 'schedule_rebuild'):
                stack.enter_context(mock.patch('agentos.server.' + name))
            stack.enter_context(self._unsplit_policy())
            jobs = stack.enter_context(mock.patch('agentos.server.Jobs'))
            jobs.return_value.reconcile.side_effect = RuntimeError('startup lock conflict')
            cleanup = stack.enter_context(mock.patch('agentos.server.shutdown_rebuild'))
            cleanup.side_effect = lambda graph: self.assertIn(
                'RuntimeError: startup lock conflict', output.getvalue())
            with redirect_stderr(output), self.assertRaisesRegex(RuntimeError, 'startup lock conflict'):
                serve(service)
            cleanup.assert_called_once_with(service.graph)
            jobs.return_value.close.assert_called_once()

    @staticmethod
    def _unsplit_policy(brain_enabled: bool = True):
        """Keep composition tests independent of the owner's live policy.

        Pins EVERY policy key serve() consults for composition — not just
        runtime.split. brain.enabled previously fell through to the live
        state-root override, so flipping the Brain off in /settings turned
        this gate lane red with no code change (2026-08-06)."""
        real_get_bool = policy_api.get_bool

        def pinned(key):
            if key == "runtime.split":
                return False
            if key == "brain.enabled":
                return brain_enabled
            return real_get_bool(key)

        return mock.patch(
            "agentos.server.policy_api.get_bool", side_effect=pinned)

    def test_startup_schedules_one_cooccurrence_rebuild_with_brain_enabled(self):
        service = mock.Mock()
        service.graph = mock.Mock()
        service.state_root = Path("state")
        service.run_startup_canaries.return_value = {}
        server = mock.Mock()
        server.serve_forever.side_effect = RuntimeError("stop")

        with self._unsplit_policy(), \
                mock.patch.dict("os.environ", {"AGENTOS_BRAIN": "on"}), \
                mock.patch("agentos.server.BackupScheduler"), \
                mock.patch("agentos.server.threading.Thread"), \
                mock.patch("agentos.server.schedule_rebuild") as rebuild, \
                mock.patch("agentos.server.Jobs"), \
                mock.patch("agentos.server.Driver"), \
                mock.patch("agentos.server.BrainDriver", **{
                    "return_value.is_alive.return_value": False}), \
                mock.patch("agentos.server.make_handler"), \
                mock.patch("agentos.server.ThreadingHTTPServer",
                           return_value=server):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                serve(service)

        rebuild.assert_called_once_with(service.graph)

    def test_startup_skips_cooccurrence_rebuild_when_brain_setting_disabled(self):
        service = mock.Mock()
        service.graph = mock.Mock()
        service.state_root = Path("state")
        service.run_startup_canaries.return_value = {}
        server = mock.Mock()
        server.serve_forever.side_effect = RuntimeError("stop")

        with mock.patch("agentos.server.policy_api.get_bool",
                        side_effect=lambda key: key not in (
                            "brain.enabled", "runtime.split")), \
                mock.patch("agentos.server.BackupScheduler"), \
                mock.patch("agentos.server.threading.Thread"), \
                mock.patch("agentos.server.schedule_rebuild") as rebuild, \
                mock.patch("agentos.server.Jobs"), \
                mock.patch("agentos.server.Driver"), \
                mock.patch("agentos.server.make_handler"), \
                mock.patch("agentos.server.ThreadingHTTPServer",
                           return_value=server):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                serve(service)

        rebuild.assert_not_called()

    def test_runtime_split_moves_worker_plane_out_of_serve(self):
        """Split mode: no in-process canaries/dispatch/Driver; a supervised
        worker child owns them and admission mirrors its heartbeat."""
        service = mock.Mock()
        service.graph = mock.Mock()
        service.state_root = Path("state")
        server = mock.Mock()
        server.serve_forever.side_effect = RuntimeError("stop")

        real_get_bool = policy_api.get_bool

        def split_get_bool(key):
            if key == "runtime.split":
                return True
            if key == "brain.enabled":
                return False
            return real_get_bool(key)

        with mock.patch("agentos.server.policy_api.get_bool",
                        side_effect=split_get_bool), \
                mock.patch("agentos.server.BackupScheduler"), \
                mock.patch("agentos.server._WorkerSupervisor") as supervisor, \
                mock.patch("agentos.server.Driver") as driver_cls, \
                mock.patch("agentos.server.Jobs"), \
                mock.patch("agentos.server.make_handler"), \
                mock.patch("agentos.server.ThreadingHTTPServer",
                           return_value=server):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                serve(service)

        service.run_startup_canaries.assert_not_called()
        service.reconcile.assert_not_called()
        service.dispatch_queued.assert_not_called()
        driver_cls.assert_not_called()
        supervisor.assert_called_once_with(service, port=4747)
        supervisor.return_value.start.assert_called_once()
        supervisor.return_value.stop.assert_called_once()
        # Admission fails closed until the worker heartbeat says otherwise.
        self.assertFalse(service.startup_canaries_ready)

    def test_serve_keeps_brain_routes_but_drives_nothing(self):
        """The Brain drivers run in the supervised ``agentos brain`` child:
        serve builds a non-driving runtime and never starts a BrainDriver."""
        from contextlib import ExitStack
        service = mock.Mock(graph=mock.Mock(), state_root=Path("state"))
        server = mock.Mock(**{"serve_forever.side_effect": RuntimeError("stop")})
        with ExitStack() as stack:
            stack.enter_context(self._unsplit_policy())
            for name in ("BackupScheduler", "_WorkerSupervisor", "schedule_rebuild", "Jobs", "make_handler"):
                stack.enter_context(mock.patch("agentos.server." + name))
            runtime_cls = stack.enter_context(mock.patch("agentos.server.BrainRuntime"))
            driver_cls = stack.enter_context(mock.patch("agentos.server.BrainDriver"))
            posture = stack.enter_context(mock.patch("agentos.server.apply_gc_posture"))
            stack.enter_context(mock.patch("agentos.server.ThreadingHTTPServer", return_value=server))
            with self.assertRaisesRegex(RuntimeError, "stop"):
                serve(service)

        runtime_cls.assert_called_once()
        self.assertIs(runtime_cls.call_args.kwargs.get("drive"), False)
        driver_cls.assert_not_called()
        # The listener must not wait for the full Brain status (2026-11-10).
        runtime_cls.return_value.status.assert_not_called()
        posture.assert_called_once_with()
        self.install_browser_runtime.assert_called_once()
        runtime_cls.return_value.close.assert_called_once_with()

    def test_relative_state_root_composition_serve_writes_nothing(self):
        """Inert relative state roots must stay diskless.

        The thread-dump registration once created state/logs/ in the
        process CWD during composition tests, which dirtied the deploy
        gate's candidate worktree and blocked every deploy."""
        service = mock.Mock()
        service.graph = mock.Mock()
        service.state_root = Path("state")
        service.run_startup_canaries.return_value = {}
        server = mock.Mock()
        server.serve_forever.side_effect = RuntimeError("stop")

        previous = os.getcwd()
        scratch = tempfile.mkdtemp()
        os.chdir(scratch)
        try:
            with self._unsplit_policy(), \
                    mock.patch("agentos.server.BackupScheduler"), \
                    mock.patch("agentos.server.threading.Thread"), \
                    mock.patch("agentos.server.schedule_rebuild"), \
                    mock.patch("agentos.server.Jobs"), \
                    mock.patch("agentos.server.Driver"), \
                    mock.patch("agentos.server.BrainDriver", **{
                        "return_value.is_alive.return_value": False}), \
                    mock.patch("agentos.server.make_handler"), \
                    mock.patch("agentos.server.ThreadingHTTPServer",
                               return_value=server):
                with self.assertRaisesRegex(RuntimeError, "stop"):
                    serve(service)
            self.assertEqual(
                os.listdir(scratch), [],
                "serve() must not write through a relative state root")
        finally:
            os.chdir(previous)

    def test_driver_fails_closed_when_barrier_missing_or_closed(self):
        """Missing/closed barrier must not dispatch (overseer fail-open fix)."""

        def one_tick(service):
            driver = Driver(service, interval=0)

            def stop_after_tick(_timeout):
                driver.stop()

            driver._stop_event.wait = stop_after_tick
            with mock.patch(
                    "agentos.server.policy_api.fast_path_enabled",
                    return_value=False):
                driver.run()

        # Plain object without the attribute: getattr default must be closed.
        bare = mock.Mock(spec=[
            "list_missions", "poll", "dispatch_queued",
            "delivery", "notifier",
            "maybe_schedule_canary_refresh", "observe_draft_ready",
            "nudge_draft_aging", "reconcile_supersession_cleanup",
        ])
        bare.list_missions.return_value = [
            {"mission_id": "approved", "state": "APPROVED"},
        ]
        bare.notifier = mock.Mock()
        self.assertFalse(hasattr(bare, "startup_canaries_ready"))
        one_tick(bare)
        bare.dispatch_queued.assert_not_called()

        closed = mock.Mock()
        closed.startup_canaries_ready = False
        closed.list_missions.return_value = [
            {"mission_id": "approved", "state": "APPROVED"},
        ]
        closed.notifier = mock.Mock()
        one_tick(closed)
        closed.dispatch_queued.assert_not_called()

        open_barrier = mock.Mock()
        open_barrier.startup_canaries_ready = True
        open_barrier.list_missions.return_value = [
            {"mission_id": "approved", "state": "APPROVED"},
        ]
        open_barrier.notifier = mock.Mock()
        one_tick(open_barrier)
        open_barrier.dispatch_queued.assert_called_once_with()
        expected_states = (
            "APPROVED", "RUNNING", "VERIFYING", "REVIEWING", "DRAFT_READY",
        )
        for service in (bare, closed, open_barrier):
            service.list_missions.assert_called_once_with(
                states=expected_states)

    def test_driver_fast_mode_polls_only_product_work(self):
        service = mock.Mock()
        service.startup_canaries_ready = True
        service.list_missions.return_value = [
            {"mission_id": "running", "state": "RUNNING"},
        ]
        service.notifier = mock.Mock()
        driver = Driver(service, interval=0)
        driver._stop_event.wait = lambda _timeout: driver.stop()

        with mock.patch(
                "agentos.server.policy_api.fast_path_enabled",
                return_value=True):
            driver.run()

        service.list_missions.assert_called_once_with(states=(
            "APPROVED", "RUNNING", "VERIFYING", "REVIEWING",
        ))
        service.poll.assert_called_once_with(mission_id="running")
        service.reconcile_supersession_cleanup.assert_not_called()

    def test_driver_fast_cleanup_observes_only_terminal_draft_settlement(self):
        service = mock.Mock()
        service.startup_canaries_ready = True
        active = [{"mission_id": "running", "state": "RUNNING"}]
        drafts = [
            {"mission_id": "closed", "state": "DRAFT_READY", "merged": False},
            {"mission_id": "merged", "state": "DRAFT_READY", "merged": True},
        ]
        service.list_missions.side_effect = lambda *, states: (
            drafts if states == ("DRAFT_READY",) else active
        )
        service.notifier = mock.Mock()
        driver = Driver(service, interval=0)
        driver._next_fast_cleanup_at = 0
        driver._stop_event.wait = lambda _timeout: driver.stop()

        with mock.patch(
                "agentos.server.policy_api.fast_path_enabled",
                return_value=True):
            driver.run()

        self.assertEqual(service.list_missions.call_args_list, [
            mock.call(states=(
                "APPROVED", "RUNNING", "VERIFYING", "REVIEWING",
            )),
            mock.call(states=("DRAFT_READY",)),
        ])
        service.observe_draft_ready.assert_called_once_with(
            "closed", settlement_only=True)
        service.nudge_draft_aging.assert_not_called()
        service.reconcile_supersession_cleanup.assert_called_once_with()
        service.retire_stale_recovery_decisions.assert_called_once_with()

    def test_driver_fast_cleanup_isolates_errors_and_keeps_its_cadence(self):
        service = mock.Mock()
        service.startup_canaries_ready = True
        drafts = [
            {"mission_id": "bad", "state": "DRAFT_READY", "merged": False},
            {"mission_id": "good", "state": "DRAFT_READY", "merged": False},
        ]
        service.list_missions.side_effect = lambda *, states: (
            drafts if states == ("DRAFT_READY",) else []
        )
        service.observe_draft_ready.side_effect = [
            RuntimeError("malformed historical draft"),
            {"observed": True, "reason": "observed_closed"},
        ]
        service.notifier = mock.Mock()
        driver = Driver(service, interval=0)
        driver._next_fast_cleanup_at = 0
        ticks = 0

        def stop_after_two_ticks(_timeout):
            nonlocal ticks
            ticks += 1
            if ticks == 2:
                driver.stop()

        driver._stop_event.wait = stop_after_two_ticks
        with mock.patch(
                "agentos.server.policy_api.fast_path_enabled",
                return_value=True), mock.patch("agentos.server.traceback.print_exc"):
            driver.run()

        draft_queries = [
            call for call in service.list_missions.call_args_list
            if call == mock.call(states=("DRAFT_READY",))
        ]
        self.assertEqual(draft_queries, [
            mock.call(states=("DRAFT_READY",)),
        ])
        self.assertEqual(service.observe_draft_ready.call_args_list, [
            mock.call("bad", settlement_only=True),
            mock.call("good", settlement_only=True),
        ])
        self.assertGreater(driver._next_fast_cleanup_at, time.monotonic())

    def test_shutdown_closes_and_joins_every_owned_worker(self):
        service = mock.Mock()
        service.graph = mock.Mock()
        service.state_root = Path("state")
        service.run_startup_canaries.return_value = {}
        server = mock.Mock()
        server.serve_forever.side_effect = RuntimeError("stop")
        backups = mock.Mock()
        backups.ident = 1
        supervisor = mock.Mock()
        jobs = mock.Mock()

        with self._unsplit_policy(brain_enabled=False), \
                mock.patch.dict("os.environ", {"AGENTOS_BRAIN": "off"}), \
                mock.patch("agentos.server.start_backup_scheduler",
                           return_value=backups), \
                mock.patch("agentos.server.schedule_rebuild"), \
                mock.patch("agentos.server.shutdown_rebuild") as shutdown, \
                mock.patch("agentos.server.Jobs", return_value=jobs), \
                mock.patch("agentos.server._WorkerSupervisor",
                           return_value=supervisor), \
                mock.patch("agentos.server.make_handler"), \
                mock.patch("agentos.server.ThreadingHTTPServer",
                           return_value=server):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                serve(service)

        server.shutdown.assert_called_once_with()
        server.server_close.assert_called_once_with()
        self.assertIs(server.daemon_threads, False)
        self.assertIs(server.block_on_close, True)
        backups.stop.assert_called_once_with()
        backups.join.assert_called_once_with()
        supervisor.start.assert_called_once_with()
        supervisor.stop.assert_called_once_with()
        jobs.close.assert_called_once_with()
        shutdown.assert_called_once_with(service.graph)


class ReadinessRefreshTest(unittest.TestCase):
    def test_product_probe_identity_binds_image_machine_and_serving_process(self):
        from agentos import server
        build = {"commit": "a" * 40, "tree": "b" * 40,
                 "exact": True, "expected_match": True}
        env = {"FLY_MACHINE_ID": "00000000000001",
               "FLY_IMAGE_REF": "registry.fly.io/agentos-core@sha256:" + "c" * 64}
        with mock.patch.dict(os.environ, env), mock.patch.object(server, '_SERVED_INSTANCE_ID', 'first'):
            before = server._served_deployment(build)
            self.assertEqual(before, server._served_deployment(build))
            self.assertEqual(before['image_digest'], 'sha256:' + 'c' * 64)
            self.assertEqual(before['machine_id'], env['FLY_MACHINE_ID'])
        with mock.patch.dict(os.environ, env), mock.patch.object(server, '_SERVED_INSTANCE_ID', 'restarted'):
            after = server._served_deployment(build)
        self.assertNotEqual(before, after)
        self.assertEqual(before['commit'], after['commit'])

    def test_product_probe_identity_refuses_incomplete_or_contradictory_build(self):
        from agentos import server
        build = {"commit": "a" * 40, "tree": "b" * 40,
                 "exact": True, "expected_match": True}
        env = {"FLY_MACHINE_ID": "00000000000001",
               "FLY_IMAGE_REF": "registry.fly.io/agentos-core@sha256:" + "c" * 64}
        for changed_build, changed_env in (({"exact": False}, {}), ({"expected_match": False}, {}),
                ({"commit": "unknown"}, {}), ({}, {"FLY_MACHINE_ID": ""}),
                ({}, {"FLY_IMAGE_REF": "registry.fly.io/agentos-core:latest"})):
            with self.subTest(build=changed_build, env=changed_env), \
                    mock.patch.dict(os.environ, {**env, **changed_env}):
                self.assertIsNone(server._served_deployment({**build, **changed_build}))

    def test_supervisor_refreshes_off_request_and_survives_failure(self):
        from agentos.server import _WorkerSupervisor
        service = mock.Mock()
        supervisor = _WorkerSupervisor(service)
        supervisor._stop_event = mock.Mock()
        supervisor._stop_event.wait.side_effect = [False, False, True]
        with mock.patch.object(supervisor, '_spawn'), \
                mock.patch('agentos.worker.read_heartbeat',
                           return_value={'canaries_ready': True, 'startup_complete': True}), \
                mock.patch('agentos.engine_health.hydrate_canary_cache',
                           side_effect=[RuntimeError('unavailable'), {}]) as refresh, \
                mock.patch('agentos.server.traceback.print_exc'):
            supervisor.run()
        self.assertEqual(refresh.call_args_list, [
            mock.call(service.graph, force=True), mock.call(service.graph, force=True)])
        self.assertTrue(service.startup_canaries_ready)


class PlanningWorkerLifecycleTest(NativeGraphCase):
    """The planning runner's thread lifecycle on the native job store. A
    planning job reaches the service through run_submitted, so that is the
    seam the tests hold open or make fail."""

    def test_close_is_warning_strict_and_waits_for_worker(self):
        entered = threading.Event()
        release = threading.Event()

        def blocking(_service, **_request):
            entered.set()
            release.wait()
            return {"state": "done"}

        service = self.make_service()
        with warnings.catch_warnings(), mock.patch(
                "agentos.storage.queued_planning.run_submitted", side_effect=blocking):
            warnings.simplefilter("error", ResourceWarning)
            jobs = Jobs(service)
            jobs.submit(
                kind="new_idea", request={"idea_text": "wait"})
            self.assertTrue(entered.wait(load_scaled(10)))
            closer = threading.Thread(target=jobs.close)
            closer.start()
            time.sleep(.02)
            self.assertTrue(closer.is_alive())
            release.set()
            closer.join(2)
            self.assertFalse(closer.is_alive())
            with self.assertRaisesRegex(RuntimeError, "closed"):
                jobs.submit(
                    kind="new_idea", request={"idea_text": "late"})
            gc.collect()

    def test_unexpected_worker_exception_reaches_thread_hook(self):
        observed = []
        raised = threading.Event()

        def explode(_service, **_request):
            raise KeyboardInterrupt("unexpected worker failure")

        service = self.make_service()
        original_hook = threading.excepthook

        def capture(args):
            observed.append(args)
            raised.set()

        threading.excepthook = capture
        try:
            with mock.patch("agentos.storage.queued_planning.run_submitted",
                            side_effect=explode):
                jobs = Jobs(service)
                jobs.submit(
                    kind="new_idea", request={"idea_text": "explode"})
                self.assertTrue(raised.wait(load_scaled(10)))
                jobs.close()
        finally:
            threading.excepthook = original_hook
        self.assertEqual(len(observed), 1)
        self.assertIs(observed[0].exc_type, KeyboardInterrupt)
        self.assertEqual(
            str(observed[0].exc_value), "unexpected worker failure")

    def test_cooccurrence_shutdown_joins_and_prevents_relaunch(self):
        entered = threading.Event()
        release = threading.Event()
        graph = self.graph

        def blocking_rebuild(_graph):
            entered.set()
            release.wait()

        with mock.patch(
                "agentos.cooccurrence.rebuild_cooccurrence",
                side_effect=blocking_rebuild):
            worker = schedule_rebuild(graph)
            self.assertIsNotNone(worker)
            self.assertTrue(entered.wait(1))
            stopped = threading.Event()
            failure = []

            def stop():
                try:
                    shutdown_rebuild(graph)
                except BaseException as exc:
                    failure.append(exc)
                finally:
                    stopped.set()

            closer = threading.Thread(target=stop)
            closer.start()
            time.sleep(.02)
            self.assertFalse(stopped.is_set())
            release.set()
            closer.join(1)
            self.assertEqual(failure, [])
            self.assertTrue(stopped.is_set())
            self.assertFalse(worker.is_alive())
            self.assertIsNone(schedule_rebuild(graph))


class _ServerRequests:
    """HTTP helpers shared by the native server fixtures."""

    def _drive_to_running(self, mission_id, *, run_id=None):
        """Put a SPEC_READY mission into RUNNING by its real causal route.

        Approval is an operator command; the launch that follows is a pipeline
        observation. There is no shortcut past either.
        """
        self.service._command(mission_id, "APPROVED", trigger="approve")
        self.service._observe(mission_id, "RUNNING", trigger="launch",
                              run_id=run_id)

    def _request(self, path, *, method="GET", body=None, headers=None, login=True):
        headers = self._request_headers(dict(headers or {}), login=login)
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, dict(error.headers), error.read()

    def _agent_headers(self, **extra):
        return {"Authorization": "Bearer test-agent-token", **extra}


class ServerTest(_ServerRequests, NativeCase):
    """The tests share one native project and one server per class, as they
    shared one SQLite graph before.

    The native server has no environment-variable Agent API token. A test
    still enables the API by setting AGENTOS_AGENT_TOKEN: before each
    request, the fixture enrolls that token once as the legacy principal, as
    the SQLite server enrolled it on its first unconfigured request. Until
    then the workspace has no bearer credential and the API is disabled."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            cls._serve()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def _serve(cls):
        cls._resources = ExitStack()
        cls.tmp = tempfile.TemporaryDirectory()
        cls._resources.callback(cls.tmp.cleanup)
        root = Path(cls.tmp.name).resolve()
        state = root / "state"
        state.mkdir()
        cls.repo = root / "repo"
        cls.repo.mkdir()
        _git(cls.repo, "init", "-b", "main")
        (cls.repo / "README.md").write_text("hi\n")
        _git(cls.repo, "add", "-A")
        _git(cls.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "init")
        cls.scope, _reader, cls.project, cls.private = scoped_identity(
            cls.admin, cls.__qualname__)
        database = Database(cls.runtime_dsn)
        cls._resources.callback(database.close)
        cls.graph = ProjectGraph(database, cls.scope, cls.project)
        cls.graph.state_root = state
        cls.identities = IdentityAdmin(cls.admin)
        persistence = PostgresServicePersistence(
            cls.graph, blobs=BlobStore(root / "blobs"),
            host=cls.identities.host(cls.scope.workspace, "server HTTP fixture"),
            notification_channels=[])
        cls._resources.callback(persistence.notifier.close)
        cls.service = make_service(
            cls.graph, state, persistence=persistence,
            oracle_transports={"stub": StubOracle(
                "stub", [proposal() for _ in range(40)]),
                               "reviewer": StubOracle("reviewer", [APPROVE_REVIEW])},
            engines={"stub": StubEngine("true")},
        )
        cls.identities.bind_checkout(
            cls.scope.workspace, cls.service.registry.host,
            cls.repo.as_posix(), cls.project)
        cls._agent_token = None
        cls.jobs = ServiceJobs(cls.service)
        cls._resources.callback(cls.jobs.close)
        # The native browser owner is the one login the host links explicitly.
        cls.graph.runtime_config = {"browser_login": BROWSER_LOGIN}
        with mock.patch("agentos.server._served_build", return_value={
            "commit": "a" * 40, "tree": "b" * 40, "exact": True,
            "expected_match": True, "reason": None,
        }):
            handler = make_handler(
                cls.service, cls.jobs, ts_identity=BROWSER_LOGIN,
                **http_authority(cls.graph))
        cls._resources.callback(handler.close_contexts)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls._resources.callback(cls.server.server_close)
        cls.port = cls.server.server_address[1]
        cls.server_thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls._resources.callback(cls.server_thread.join)
        cls._resources.callback(cls.server.shutdown)

    @classmethod
    def tearDownClass(cls):
        resources = getattr(cls, "_resources", None)
        if resources is not None:
            resources.close()
        super().tearDownClass()

    def setUp(self):
        # NativeCase.setUp would provision a fresh project the server never sees.
        pass

    def _request_headers(self, headers, *, login):
        self._enroll_agent_token()
        if login and "Authorization" not in headers:
            # The native browser owner always arrives with the linked login.
            headers.setdefault(TS_LOGIN_HEADER, BROWSER_LOGIN)
        return headers

    @classmethod
    def _enroll_agent_token(cls):
        """Enroll AGENTOS_AGENT_TOKEN once, as the legacy principal."""
        token = os.environ.get("AGENTOS_AGENT_TOKEN")
        if not token or cls._agent_token is not None:
            return
        cls.agent_principal = principal = cls.identities.principal(
            cls.scope.workspace,
            cls.identities.person(cls.scope.workspace, "legacy agent"),
            provider="legacy-agent-api", subject=LEGACY_PRINCIPAL_ID)
        # A writer of every project: Idea lifecycle writes need complete
        # workspace visibility, as the SQLite store's one graph gave.
        for project in (cls.project, cls.private):
            cls.identities.membership(
                cls.scope.workspace, project, principal, "writer")
        CredentialAdmin(cls.admin, cls.scope.workspace).enroll(
            LEGACY_PRINCIPAL_ID, token)
        cls._agent_token = token

    def test_staged_work_preview_and_operator_routes(self):
        routes = {
            "/": (b'id="work-main"', b"/work.js?v="),
            "/work": (b'id="work-main"', b"/work.js?v="),
            "/work/": (b'id="work-main"', b"/work.js?v="),
            "/work-preview?proof=fixture": (
                b'id="work-main"', b"/work.js?v="),
            "/operator": (b'id="command-center"', b"/app.js?v="),
            "/operator/": (b'id="command-center"', b"/app.js?v="),
            "/index.html": (b'id="command-center"', b"/app.js?v="),
            "/brain": (b'id="command-center"', b"/app.js?v="),
            "/pulse": (b'id="pulse-main"', b"/pulse.js"),
        }
        for route, signatures in routes.items():
            with self.subTest(route=route):
                status, headers, body = self._request(route)
                self.assertEqual(status, 200)
                cookie = headers.get("Set-Cookie", "")
                self.assertIn("agentos_csrf=", cookie)
                self.assertIn("Path=/", cookie)
                self.assertIn("SameSite=Strict", cookie)
                self.assertEqual(
                    headers.get("Cache-Control"), "no-cache, must-revalidate")
                for signature in signatures:
                    self.assertIn(signature, body)

    def test_http_error_body_owner_is_closed(self):
        body = tempfile.TemporaryFile()
        body.write(b"failure")
        body.seek(0)
        error = urllib.error.HTTPError(
            "http://example.test", 409, "conflict", {}, body)
        with mock.patch("urllib.request.urlopen", side_effect=error):
            status, _, payload = self._request("/failure")
        self.assertEqual((status, payload), (409, b"failure"))
        self.assertTrue(body.closed)

    def test_get_endpoints_read_only(self):
        view = self.service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        mission_id = view["mission_id"]
        before = self.service.show(mission_id)
        for path in ("/api/v1/missions", f"/api/v1/missions/{mission_id}",
                     "/api/v1/decisions", f"/api/v1/lineage/{mission_id}",
                     f"/api/v1/subgraph/{mission_id}", "/api/v1/scoreboard",
                     f"/api/v1/missions/{mission_id}/evidence-pack",
                     "/api/v1/graph",
                     "/api/v1/graph?types=Mission&kinds=all&limit=10",
                     "/api/v1/doctor", "/api/v1/readiness"):
            status, _, _ = self._request(path)
            self.assertEqual(status, 200, path)
        after = self.service.show(mission_id)
        self.assertEqual(before["state"], after["state"])
        self.assertEqual(before["updated_at"], after["updated_at"])
        status, _, body = self._request("/api/v1/doctor")
        self.assertEqual(status, 200)
        self.assertIn("usage", json.loads(body))

    def test_browser_doctor_preserves_shape_without_live_host_probes(self):
        report = {
            "projection": "shallow",
            "usage": {"status": "deferred"},
            "hosts": {"status": "deferred"},
            "graph_db": {"canonical": True},
        }
        with mock.patch(
                "agentos.server.agent_doctor_projection",
                return_value=report) as diagnostic:
            status, _, body = self._request("/api/v1/doctor")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), report)
        # The native server composes the request's own service for the project.
        diagnostic.assert_called_once()
        (served,) = diagnostic.call_args.args
        self.assertIsInstance(served, MissionService)
        self.assertEqual(served.graph.project, self.project)

    def test_browser_and_agent_doctor_share_no_scan_projection(self):
        if type(self) is not ServerTest:
            self.skipTest("base fixture only; subclasses share class state")
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            with (
                mock.patch.object(
                    self.graph, "verify_integrity",
                    side_effect=AssertionError("full integrity scan")),
                mock.patch(
                    "agentos.doctor.burn_report",
                    side_effect=AssertionError("burn aggregation")),
                mock.patch(
                    "agentos.doctor.lifetime_usage",
                    side_effect=AssertionError("lifetime aggregation")),
                mock.patch(
                    "agentos.doctor.scan",
                    side_effect=AssertionError("skill scan")),
                mock.patch(
                    "agentos.doctor.completed_backups",
                    side_effect=AssertionError("backup enumeration")),
                mock.patch(
                    "agentos.doctor.completed_mirrored",
                    side_effect=AssertionError("mirror enumeration")),
                mock.patch(
                    "agentos.doctor.diagnose_hosts",
                    side_effect=AssertionError("host probe/config scan")),
                mock.patch(
                    "agentos.doctor.subprocess.run",
                    side_effect=AssertionError("live executable probe")),
                mock.patch.object(
                    self.service, "engine_capabilities",
                    side_effect=AssertionError("canary cache hydration")),
            ):
                browser_status, _, browser_body = self._request(
                    "/api/v1/doctor")
                agent_status, _, agent_body = self._request(
                    "/api/agent/v1/doctor", headers=self._agent_headers())
            self.assertEqual((browser_status, agent_status), (200, 200))
            self.assertEqual(json.loads(browser_body), json.loads(agent_body))
            report = json.loads(browser_body)
            self.assertEqual(report["projection"], "shallow")
            self.assertEqual(report["chain"]["status"], "deferred")
            self.assertEqual(report["backups"]["status"], "deferred")
            self.assertEqual(report["worktrees_on_disk"]["status"], "deferred")
            self.assertEqual(report["github_quota"]["deferrals_status"], "deferred")
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_readiness_is_compact_exact_and_cheap(self):
        status, headers, body = self._request("/api/v1/readiness")
        self.assertEqual(status, 200)
        self.assertLess(len(body), 5 * 1024)
        readiness = json.loads(body)
        self.assertEqual(readiness["status"], "ready")
        self.assertRegex(readiness["build"]["commit"], r"^[0-9a-f]{40}$")
        self.assertTrue(readiness["build"]["exact"])
        self.assertEqual(headers["X-AgentOS-Commit"], readiness["build"]["commit"])
        self.assertRegex(
            readiness["policy"]["digest"], r"^sha256:[0-9a-f]{64}$",
        )
        self.assertTrue(readiness["state"]["compatible"])
        # The endpoint must be bounded (tripwire), but a hard 100ms wall
        # bound measures host contention, not the code: the candidate gate
        # runs beside live serve and observed ~241ms on healthy builds
        # (2026-07-26/27 deploy-blocking flake). The strict 100ms SLO stays
        # enforced where it matters: the deploy-time readiness proof.
        self.assertLess(readiness["elapsed_ms"], 5000)
        self.assertEqual(
            set(readiness["critical_dependencies"]),
            {"graph", "policy", "startup_canaries", "engine_canaries", "probe"},
        )
        # Without a background probe the route reads the graph itself.
        self.assertEqual(readiness["probe"], {"source": "request", "status": "fresh",
                                              "fresh": True, "age_ms": 0.0})
        # Self-report must stay internally consistent with the 100ms SLO.
        self.assertEqual(
            readiness["latency_slo"],
            "met" if readiness["elapsed_ms"] <= 100 else "missed")
        self.assertEqual(
            readiness["critical_dependencies"]["engine_canaries"],
            "not_configured",
        )
        # The worker's last startup barrier, by phase (hot-restart step 5).
        self.assertIn("worker_startup", readiness)

        build = {
            "commit": "a" * 40, "tree": "b" * 40, "exact": True,
            "expected_match": True, "reason": None,
        }
        policy = {"status": "ready", "digest": "sha256:" + "c" * 64}
        projection = readiness_projection(
            self.service, build=build, policy=policy,
            canaries={"status": "starting", "configured": 1, "failed": 0,
                      "healthy_execution_engines": 0,
                      "engines": [{"engine": "stub", "state": "unobserved",
                                   "passed": False, "observed_at": None}]},
        )
        self.assertEqual(projection["status"], "not_ready")
        self.assertEqual(
            projection["critical_dependencies"]["startup_canaries"],
            "starting",
        )

    def test_readiness_serves_the_background_probe_and_refuses_a_stale_one(self):
        from agentos.storage.runtime_health import ReadinessProbe
        clock = [1000.0]
        probe = ReadinessProbe(self.graph, self.service.state_root, max_age=30.0,
                               clock=lambda: clock[0])
        deps = self.server.RequestHandlerClass.route_deps
        deps.readiness_probe = probe
        try:
            # The deploy probe is a bare loopback GET with no login header.
            # The first request before any supervisor tick takes the reads itself.
            status, _, body = self._request("/api/v1/readiness", login=False)
            self.assertEqual(status, 200)
            first = json.loads(body)
            self.assertEqual(first["status"], "ready")
            self.assertEqual(first["critical_dependencies"]["probe"], "fresh")
            self.assertEqual(first["probe"]["source"], "background")
            self.assertEqual(first["probe"]["status"], "fresh")
            self.assertEqual(first["probe"]["age_ms"], 0.0)
            self.assertEqual(first["probe"]["max_age_ms"], 30000.0)
            self.assertTrue(first["probe"]["fresh"])
            self.assertEqual(first["probe"]["observed_at"], probe.snapshot()["observed_at"])
            self.assertIsInstance(first["probe"]["probe_ms"], float)
            # Fast path: the route never waits on the graph once a snapshot exists.
            clock[0] += 12.0
            with mock.patch("agentos.storage.runtime_health.state",
                            side_effect=AssertionError("readiness read the graph")), \
                    mock.patch("agentos.storage.runtime_health.dispatchability",
                               side_effect=AssertionError("readiness read admission")):
                status, _, body = self._request("/api/v1/readiness", login=False)
                self.assertEqual(status, 200)
                served = json.loads(body)
                self.assertEqual(served["probe"]["age_ms"], 12000.0)
                self.assertFalse(served["disk"]["below_floor"])
                self.assertEqual(served["state"]["status"], "ready")
                # A snapshot past its bound no longer proves a live service.
                clock[0] += 18.5
                status, _, body = self._request("/api/v1/readiness", login=False)
                self.assertEqual(status, 503)
                stale = json.loads(body)
                self.assertEqual(stale["status"], "not_ready")
                self.assertEqual(stale["critical_dependencies"]["probe"], "stale")
                self.assertEqual(stale["probe"]["status"], "stale")
                self.assertFalse(stale["probe"]["fresh"])
                self.assertEqual(stale["probe"]["age_ms"], 30500.0)
                self.assertEqual(stale["critical_dependencies"]["graph"], "ready")
            # A refresh takes the reads once and the route is ready again.
            probe.refresh()
            status, _, body = self._request("/api/v1/readiness", login=False)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["probe"]["age_ms"], 0.0)
        finally:
            deps.readiness_probe = None

    def test_supervisor_tick_refreshes_the_readiness_probe(self):
        from agentos.server import _WorkerSupervisor
        service = mock.Mock()
        probe = mock.Mock()
        probe.refresh.side_effect = [RuntimeError("storage down"), {}]
        supervisor = _WorkerSupervisor(service, readiness_probe=probe)
        supervisor._stop_event = mock.Mock()
        supervisor._stop_event.wait.side_effect = [False, False, True]
        with mock.patch.object(supervisor, '_spawn'), \
                mock.patch('agentos.worker.read_heartbeat',
                           return_value={'canaries_ready': True, 'startup_complete': True}), \
                mock.patch('agentos.engine_health.hydrate_canary_cache', return_value={}), \
                mock.patch('agentos.server.traceback.print_exc') as printed:
            supervisor.run()
        self.assertEqual(probe.refresh.call_count, 2)
        self.assertEqual(printed.call_count, 1)

    @mock.patch.dict(os.environ, {"AGENTOS_DISK_FLOOR_BYTES": str(10 * 1024 ** 3)})
    def test_readiness_reports_disk_and_holds_dispatch_below_the_floor(self):
        build = dict(commit="a" * 40, tree="b" * 40, exact=True,
                     expected_match=True, reason=None)
        policy = dict(status="ready", digest="sha256:" + "c" * 64)
        canaries = dict(status="not_configured", configured=0, failed=0,
                        healthy_execution_engines=0, engines=[])
        cache = Path(self.service.state_root) / "repository-index"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "evictions.json").write_text(json.dumps(
            {"count": 3, "bytes": 2 * 1024 ** 3, "last_at": time.time()}))
        try:
            # This test asserts the default floor, so it pins it: the gate
            # shards and prove run with the floor disabled, because a
            # disposable test process must not be held by the volume it runs
            # on (the Fly gate machine has about 7 GiB free).
            with mock.patch(
                    "agentos.storage.runtime_health.disk_floor_bytes",
                    return_value=10 * 1024 ** 3), mock.patch(
                    "agentos.storage.runtime_health.shutil.disk_usage",
                    return_value=mock.Mock(free=50 * 1024 ** 3)):
                healthy = readiness_projection(
                    self.service, build=build, policy=policy, canaries=canaries)
            self.assertEqual(healthy["status"], "ready")
            disk = healthy["disk"]
            self.assertEqual(disk["free_bytes"], 50 * 1024 ** 3)
            self.assertEqual(disk["floor_bytes"], 10 * 1024 ** 3)
            self.assertFalse(disk["below_floor"])
            self.assertEqual(
                disk["repository_index_cache"]["ceiling_bytes"], 4 * 1024 ** 3)
            self.assertEqual(
                disk["repository_index_cache"]["evictions"]["count"], 3)
            self.assertEqual(len(disk["warnings"]), 1)
            self.assertIn("evicted 3 entries", disk["warnings"][0])

            with mock.patch(
                    "agentos.storage.runtime_health.shutil.disk_usage",
                    return_value=mock.Mock(free=1024 ** 3)):
                low = readiness_projection(
                    self.service, build=build, policy=policy, canaries=canaries)
            self.assertTrue(low["disk"]["below_floor"])
            self.assertIn("below the 10 GiB execution floor",
                          low["disk"]["warnings"][0])
            self.assertFalse(low["missions_dispatchable"])
            self.assertEqual(
                low["missions_dispatchable_reason"], "disk.below_floor")
        finally:
            (cache / "evictions.json").unlink()

    def test_readiness_rejects_contradictory_identity(self):
        build = {
            "commit": "a" * 40, "tree": "b" * 40, "exact": False,
            "expected_match": False, "reason": "expected_commit_mismatch",
        }
        policy = {"status": "ready", "digest": "sha256:" + "c" * 64}
        projection = readiness_projection(
            self.service, build=build, policy=policy,
            canaries={"status": "degraded", "configured": 1, "failed": 1,
                      "healthy_execution_engines": 0,
                      "engines": [{"engine": "stub", "state": "unhealthy",
                                   "passed": False, "observed_at": time.time()}]},
        )
        self.assertEqual(projection["status"], "not_ready")
        self.assertEqual(
            projection["critical_dependencies"]["engine_canaries"],
            "degraded",
        )


    def test_agent_interrupted_reservation_returns_ambiguous_conflict(self):
        from agentos.idempotency import Decision
        from agentos.storage.replay import RequestReplay

        key = "crashed-http-01"
        route = "/api/agent/v1/backlog"
        body = {"text": "possibly committed", "repo_root": self.repo.as_posix()}
        committed = self.service.queue_idea(
            body["text"], body["repo_root"], "crashed-agent")
        begin = RequestReplay.begin

        def reserved_by_a_dead_process(replay, principal, request_key, *args, **kwargs):
            # The reservation a crashed process left: neither pending here
            # nor completed, so the native store answers ambiguous.
            if request_key == key:
                return Decision("ambiguous")
            return begin(replay, principal, request_key, *args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENTOS_AGENT_TOKEN": "test-agent-token"}), \
                mock.patch.object(RequestReplay, "begin", reserved_by_a_dead_process):
            response = self._request(
                route, method="POST", body=body,
                headers=self._agent_headers(**{"Idempotency-Key": key}))
        self.assertEqual(response[0], 409)
        self.assertEqual(json.loads(response[2])["error"], "idempotency_incomplete")
        matches = [
            item for item in self.service.queued_ideas()
            if item.get("text") == "possibly committed"
        ]
        self.assertEqual([item["idea_id"] for item in matches], [committed["id"]])

    def test_policy_identity_binds_constitutional_semantics(self):
        before = policy_identity(self.service.state_root)["digest"]
        key = "safety.kernel_sandbox"
        original = policy_api.REGISTRY[key]
        with mock.patch.dict(
            policy_api.REGISTRY,
            {key: replace(original, safety_floor=not original.safety_floor)},
        ):
            after = policy_identity(self.service.state_root)["digest"]
        self.assertNotEqual(before, after)

    def test_readiness_tracks_external_and_api_policy_hot_reload(self):
        policy_path = policy_api.policy_path(self.service.state_root)
        store = policy_api.PolicyStore(policy_path)
        original = store.get_float("driver.poll_seconds")
        status, _, body = self._request("/api/v1/readiness")
        self.assertEqual(status, 200)
        initial_digest = json.loads(body)["policy"]["digest"]

        store.set_value("driver.poll_seconds", 7.0, "external-test", graph=self.service.graph)
        status, _, body = self._request("/api/v1/readiness")
        self.assertEqual(status, 200)
        external_digest = json.loads(body)["policy"]["digest"]
        self.assertNotEqual(external_digest, initial_digest)

        store.set_value("driver.poll_seconds", original, "external-restore", graph=self.service.graph)
        with mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(self.service.state_root)},
        ):
            policy_api.reset_store()
            csrf = {
                "Cookie": "agentos_csrf=policy-readiness",
                "X-Agentos-Csrf": "policy-readiness",
            }
            status, _, _ = self._request(
                "/api/v1/policy/driver.poll_seconds",
                method="POST", body={"value": 8.0}, headers=csrf,
            )
            self.assertEqual(status, 200)
            status, _, body = self._request("/api/v1/readiness")
            self.assertEqual(status, 200)
            api_digest = json.loads(body)["policy"]["digest"]
            self.assertNotEqual(api_digest, initial_digest)
        policy_api.PolicyStore(policy_path).set_value(
            "driver.poll_seconds", original, "api-restore", graph=self.service.graph,
        )
        policy_api.reset_store()

    def test_build_identity_derives_git_and_rejects_injected_commit(self):
        outputs = [
            subprocess.CompletedProcess([], 0, "a" * 40 + "\n", ""),
            subprocess.CompletedProcess([], 0, "b" * 40 + "\n", ""),
            subprocess.CompletedProcess([], 0, "", ""),
        ]
        with mock.patch.dict(
            os.environ, {"AGENTOS_BUILD_COMMIT": "c" * 40},
        ), mock.patch(
            "agentos.server.subprocess.run", side_effect=outputs,
        ):
            build = _served_build()
        self.assertEqual(build["commit"], "a" * 40)
        self.assertEqual(build["tree"], "b" * 40)
        self.assertFalse(build["exact"])
        self.assertFalse(build["expected_match"])
        self.assertEqual(build["reason"], "expected_commit_mismatch")

    def test_build_identity_without_git_reads_only_a_valid_image_stamp(self):
        from agentos import server as server_mod
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            build = server_mod._image_build(repository, None)
            self.assertEqual(build["reason"], "git_identity_unavailable")
            self.assertFalse(build["exact"])
            stamp = repository / "build-stamp.json"
            stamp.write_text(json.dumps({"commit": "A" * 40, "tree": "b" * 40}))
            build = server_mod._image_build(repository, None)
            self.assertEqual((build["commit"], build["tree"], build["exact"], build["source"]),
                             ("a" * 40, "b" * 40, True, "image_stamp"))
            build = server_mod._image_build(repository, "c" * 40)
            self.assertFalse(build["exact"])
            self.assertEqual(build["reason"], "expected_commit_mismatch")
            for bad in ('{"commit": "abc", "tree": "%s"}' % ("b" * 40), '[]', 'not json'):
                stamp.write_text(bad)
                build = server_mod._image_build(repository, None)
                self.assertFalse(build["exact"])
                self.assertIsNone(build["commit"])
        with mock.patch("agentos.server.subprocess.run", side_effect=OSError("no git")), \
                mock.patch("agentos.server._image_build", return_value={"exact": True}) as image:
            self.assertEqual(_served_build(), {"exact": True})
        image.assert_called_once()

    def test_vendor_asset_served_immutable(self):
        status, headers, body = self._request("/vendor/force-graph.min.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers.get("Content-Type", ""))
        self.assertIn("immutable", headers.get("Cache-Control", ""))
        self.assertGreater(len(body), 50_000)
        status, _, _ = self._request("/vendor/nope.js")
        self.assertEqual(status, 404)

    def test_scoreboard_subgraph_and_evidence_pack_shapes(self):
        view = self.service.new_idea(
            idea_text="shapes", repo_root=self.repo.as_posix(), engine="stub",
        )
        mission_id = view["mission_id"]
        status, _, body = self._request("/api/v1/scoreboard")
        self.assertEqual(status, 200)
        report = json.loads(body)
        self.assertIn("engines", report)
        self.assertIn("flaky_commands", report)
        status, _, body = self._request(f"/api/v1/subgraph/{mission_id}")
        self.assertEqual(status, 200)
        subgraph = json.loads(body)
        self.assertEqual(subgraph["root"]["id"], mission_id)
        self.assertTrue(subgraph["nodes"])
        status, headers, body = self._request(
            f"/api/v1/missions/{mission_id}/evidence-pack")
        self.assertEqual(status, 200)
        pack = json.loads(body)
        self.assertEqual(pack["format"], "agentos-evidence-pack")
        self.assertEqual(pack["mission"]["id"], mission_id)
        status, headers, body = self._request(
            f"/api/v1/missions/{mission_id}/evidence-pack?format=markdown")
        self.assertEqual(status, 200)
        self.assertIn("text/markdown", headers.get("Content-Type", ""))
        self.assertIn(b"# Evidence pack", body)

    def test_agent_scoreboard_and_evidence_pack(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            view = self.service.new_idea(
                idea_text="agent shapes", repo_root=self.repo.as_posix(),
                engine="stub")
            mission_id = view["mission_id"]
            status, _, _ = self._request("/api/agent/v1/scoreboard")
            self.assertEqual(status, 401)  # bearer required
            status, _, body = self._request(
                "/api/agent/v1/scoreboard", headers=self._agent_headers())
            self.assertEqual(status, 200)
            self.assertIn("engines", json.loads(body))
            status, _, body = self._request(
                f"/api/agent/v1/missions/{mission_id}/evidence-pack",
                headers=self._agent_headers())
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["mission"]["id"], mission_id)
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_mission_stream_with_run_limit_and_without_run(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            without_run = self.service.new_idea(
                idea_text="no stream", repo_root=self.repo.as_posix(),
                engine="stub")["mission_id"]
            status, _, body = self._request(
                f"/api/agent/v1/missions/{without_run}/stream",
                headers=self._agent_headers())
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), [])

            with_run = self.service.new_idea(
                idea_text="stream", repo_root=self.repo.as_posix(),
                engine="stub")["mission_id"]
            run_dir = Path(self.tmp.name) / "runs" / with_run
            run_dir.mkdir(parents=True)
            (run_dir / "stdout").write_text("".join(
                json.dumps(event) + "\n" for event in (
                    {"type": "thread.started"},
                    {"type": "item.completed", "item": {
                        "type": "agent_message", "text": "working"}},
                    {"type": "turn.completed", "usage": {
                        "input_tokens": 2, "output_tokens": 3}},
                )))
            run = self.graph.put_node(
                "Run", {"engine": "codex", "run_dir": str(run_dir)},
                {"creator": "test"})
            self.graph.put_edge(with_run, run.id, "executed_as")
            self._drive_to_running(with_run, run_id=run.id)
            status, _, body = self._request(
                f"/api/agent/v1/missions/{with_run}/stream?limit=2",
                headers=self._agent_headers())
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), [
                "» working", "✓ turn complete (5 tokens)"])
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_post_without_csrf_denied(self):
        status, _, body = self._request(
            "/api/v1/ideas", method="POST", body={"text": "x"},
        )
        self.assertEqual(status, 403)
        self.assertIn(b"csrf_required", body)

    def test_push_device_registration_auth_validation_and_append_only_rotation(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        route = "/api/v1/push/devices"
        token1 = "ab" * 32
        token2 = "cd" * 32
        registration = {
            "device_id": "ios-12345678-1234-1234-1234-123456789abc",
            "token": token1,
            "bundle_id": "com.btm.agentos",
            "environment": "sandbox",
        }
        fingerprints = {
            hashlib.sha256(bytes.fromhex(token)).hexdigest()
            for token in (token1, token2)
        }
        log_lines = []

        def capture_log(_handler, fmt, *args):
            log_lines.append(fmt % args)

        log_patch = mock.patch.object(
            self.server.RequestHandlerClass, "log_message", new=capture_log)
        log_patch.start()
        try:
            status, _, auth_body = self._request(
                route, method="POST", body=registration)
            self.assertEqual(status, 401)
            self.assertNotIn(token1, auth_body.decode())
            for fingerprint in fingerprints:
                self.assertNotIn(fingerprint, auth_body.decode())
            headers = self._agent_headers()
            status, _, body = self._request(
                route, method="POST", body={**registration, "token": "nope"},
                headers=headers)
            self.assertEqual(status, 400)
            self.assertNotIn(b"nope", body)

            status, _, first_body = self._request(
                route, method="POST", body=registration, headers=headers)
            self.assertEqual(status, 200)
            first = json.loads(first_body)
            self.assertTrue(first["created"])
            self.assertNotIn(token1, first_body.decode())

            status, _, same_body = self._request(
                route, method="POST", body=registration, headers=headers)
            same = json.loads(same_body)
            self.assertFalse(same["created"])
            self.assertEqual(same["registration_id"], first["registration_id"])

            status, _, rotated_body = self._request(
                route, method="POST", body={**registration, "token": token2},
                headers=headers)
            rotated = json.loads(rotated_body)
            self.assertTrue(rotated["created"])
            self.assertEqual(rotated["supersedes"], first["registration_id"])
            events = [node for node in self.graph.nodes_of_type("Event", limit=1000)
                      if node.payload.get("kind") == "push.device_registered"
                      and node.payload.get("token_fingerprint") in fingerprints]
            self.assertEqual(len(events), 2)
            for event in events:
                self.assertEqual(set(event.payload), {
                    "kind", "token_fingerprint", "platform", "registered_at"})
                self.assertEqual(event.payload["platform"], "ios")
                self.assertNotIn(token1, json.dumps(event.payload))
                self.assertNotIn(token2, json.dumps(event.payload))
            self.assertNotIn(token1, rotated_body.decode())
            self.assertNotIn(token2, rotated_body.decode())
            self.assertNotIn(events[-1].payload["token_fingerprint"],
                             rotated_body.decode())
            edges = self.graph.neighbors(
                rotated["registration_id"], edge_type="supersedes", direction="out")
            self.assertEqual([node.id for _, node in edges], [first["registration_id"]])
            # The native store keeps the token private to the registering principal.
            devices = PushRegistry(ProjectGraph(
                self.graph.database, Scope(self.scope.workspace, self.agent_principal),
                self.project)).current_devices()
            (stored,) = [device for device in devices
                         if device.device_id == registration["device_id"]
                         and device.bundle_id == registration["bundle_id"]
                         and device.environment == "sandbox"]
            self.assertEqual(stored.token, token2)
            rows = [(device.token,) for device in devices
                    if device.device_id == registration["device_id"]]
            self.assertEqual(rows, [(token2,)])
            self.assertNotIn(token1, repr(rows))
            captured_logs = "\n".join(log_lines)
            for secret in (token1, token2, *fingerprints):
                self.assertNotIn(secret, captured_logs)
        finally:
            log_patch.stop()
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_push_device_idempotency_key_replays_without_token_disclosure(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            headers = {**self._agent_headers(), "Idempotency-Key": "push-retry-1"}
            body = {"device_id": "ios-idempotent-device", "token": "ef" * 32,
                    "bundle_id": "com.btm.agentos", "environment": "production"}
            first = self._request("/api/v1/push/devices", method="POST",
                                  body=body, headers=headers)
            second = self._request("/api/v1/push/devices", method="POST",
                                   body=body, headers=headers)
            self.assertEqual(first[0], 200)
            self.assertEqual(first[2], second[2])
            self.assertNotIn(body["token"].encode(), first[2])
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_post_with_csrf_accepted(self):
        status, _, body = self._request(
            "/api/v1/ideas", method="POST",
            # The native server routes a POST only to an enrolled repository.
            body={"text": "will fail later", "repo_root": self.repo.as_posix(),
                  "engine": "stub"},
            headers={"Cookie": "agentos_csrf=tok123",
                     "X-Agentos-Csrf": "tok123"},
        )
        self.assertEqual(status, 202)
        self.assertIn(b"job_id", body)

    def test_browser_routes_take_the_owner_from_authentication(self):
        """A body ``actor`` never names the person; queueing wakes the Brain."""
        from types import SimpleNamespace
        csrf = {"Cookie": "agentos_csrf=o1", "X-Agentos-Csrf": "o1"}
        wakes = []
        # The native server hands each owner request a Brain scoped to its
        # project; the resident Brain here only counts wake-ups.
        self._use_brain_runtime(SimpleNamespace(
            service=self.service, _lock=threading.Lock(), _retiring_drivers=None,
            assistant=None, operator=None,
            wake_up=lambda role="operator": wakes.append(1)))
        try:
            status, _, body = self._request(
                "/api/v1/backlog", method="POST",
                body={"text": "typed by the owner", "actor": "mallory",
                      "repo_root": self.repo.as_posix()}, headers=csrf)
            self.assertEqual(status, 200)
            queued = self.graph.require(json.loads(body)["id"])
            # The native owner is the linked login's principal.
            owner = str(self.scope.principal)
            self.assertEqual(queued.provenance["creator"], owner)
            status, _, body = self._request(
                "/api/v1/work", method="POST",
                body={"text": "typed by the owner too", "actor": "mallory",
                      "repo_root": self.repo.as_posix()}, headers=csrf)
            self.assertEqual(status, 201)
            created = self.graph.require(
                json.loads(body)["source_ref"]["id"])
            self.assertEqual(created.provenance["creator"], owner)
        finally:
            self._use_brain_runtime(None)
        self.assertEqual(len(wakes), 2)

    def _use_brain_runtime(self, runtime):
        """Point the native request contexts at another resident Brain and
        drop the handlers composed for the previous one."""
        contexts = self.server.RequestHandlerClass.close_contexts.__self__
        with contexts.lock:
            for _service, jobs, _handler in contexts.contexts.values():
                jobs.close()
            contexts.contexts.clear()
            contexts.brain_runtime = runtime

    def test_cockpit_backlog_csrf_queue_list_and_plan_job(self):
        status, _, _ = self._request(
            "/api/v1/backlog", method="POST",
            body={"text": "later", "repo_root": self.repo.as_posix()})
        self.assertEqual(status, 403)
        csrf_headers = {"Cookie": "agentos_csrf=q1", "X-Agentos-Csrf": "q1"}
        status, _, body = self._request(
            "/api/v1/backlog", method="POST",
            body={"text": "later", "repo_root": self.repo.as_posix(),
                  "tags": ["docs"]}, headers=csrf_headers)
        self.assertEqual(status, 200)
        idea_id = json.loads(body)["id"]
        status, _, body = self._request("/api/v1/backlog")
        self.assertEqual(json.loads(body)[0]["idea_id"], idea_id)
        status, _, body = self._request(
            f"/api/v1/backlog/{idea_id}/plan", method="POST",
            body={"engine": "stub", "execution_engine": "stub",
                  "review_engine": "reviewer", "role": "reviewer"},
            headers=csrf_headers)
        self.assertEqual(status, 202)
        job_id = json.loads(body)["job_id"]
        request = self.jobs.get(job_id)["request"]
        self.assertEqual(request["execution_engine"], "stub")
        self.assertEqual(request["review_engine"], "reviewer")
        self.assertEqual(request["role"], "reviewer")

    def test_agent_spec_validation_preserves_typed_errors(self):
        deps = self.server.RequestHandlerClass.route_deps
        cases = (
            (OracleError("routing.execution_effort_not_honored", {
                "field": "execution_effort", "engine": "grok",
                "remedy": "Select a supported engine."}), 400,
             "routing.execution_effort_not_honored"),
            (OracleError("routing.owner_setting_invalid", {
                "field": "execution_host", "requested": "",
                "owner_action": "Use a non-empty host name."}), 400,
             "routing.owner_setting_invalid"),
            (RuntimeError("unexpected storage failure"), 500, "internal_error"),
            # A lost race with another writer is a conflict to read again.
            (WorkflowError("workflow.stale_version", {"expected": 3, "actual": 4}), 409, "service_conflict"),
            (WorkflowError("workflow.unknown_trigger", "x"), 500, "internal_error"),
        )
        for error, expected_status, code in cases:
            with self.subTest(code=code), \
                    mock.patch.dict(os.environ, {"AGENTOS_AGENT_TOKEN": "test-agent-token"}), \
                    mock.patch.object(type(deps.repositories), "observe_submission_base", return_value={}), \
                    mock.patch.object(MissionService, "submit_spec", side_effect=error):
                status, _, body = self._request("/api/agent/v1/specs", method="POST",
                    body={"spec": {"goal": "Validate owner controls"}, "repo_root": str(self.repo)},
                    headers=self._agent_headers())
            value = json.loads(body)
            self.assertEqual(status, expected_status, value)
            self.assertEqual(value["error"], code)
            if expected_status == 409:
                self.assertEqual(value["service_code"], "workflow.stale_version")
            if isinstance(error, OracleError):
                self.assertEqual(value["service_code"], code)
                self.assertIn(error.detail["field"], value["detail"])

    def test_native_retry_state_refusals_are_conflicts_not_internal_errors(self):
        # A retry that must be reconciled first answered 500 internal_error
        # on the core (2026-10-14); it is the job's state, so 409.
        from agentos.errors import ServiceError
        from agentos.storage.database import StorageError
        from agentos.storage.job_service import retry_service_job
        from agentos.storage.project_graph import ProjectGraph
        from types import SimpleNamespace
        native = SimpleNamespace(graph=mock.Mock(spec=ProjectGraph))
        for code, mapped in (("storage.job_reconciliation_required", "planning.retry.reconciliation_required"),
                             ("storage.job_retry_refused", "planning.retry.refused")):
            jobs = mock.Mock(retry=mock.Mock(side_effect=StorageError(code)))
            with self.assertRaises(ServiceError) as raised:
                retry_service_job(native, jobs, "job-1")
            self.assertEqual(raised.exception.code, mapped)
        jobs = mock.Mock(retry=mock.Mock(side_effect=StorageError("storage.database_unavailable")))
        with self.assertRaises(StorageError):
            retry_service_job(native, jobs, "job-1")  # a real storage failure is not relabelled

    def test_native_retry_reconciles_a_fenced_attempt_itself(self):
        # Reconcile-then-retry was an operator ritual (2026-10-27); the retry
        # now settles the fenced attempt the way the automatic sweep does.
        from agentos.storage.database import StorageError
        from agentos.storage.job_service import retry_service_job
        from agentos.storage.project_graph import ProjectGraph
        from types import SimpleNamespace
        native = SimpleNamespace(graph=mock.Mock(spec=ProjectGraph))
        retried = {"job_id": "job-1", "status": "queued", "attempt": 3}
        jobs = mock.Mock(
            retry=mock.Mock(side_effect=[StorageError("storage.job_reconciliation_required"), retried]),
            get=mock.Mock(return_value={"job_id": "job-1", "reconciliation_required": True, "version": 7}),
            reconcile_job=mock.Mock(return_value={"disposition": "fenced_without_proposal"}))
        self.assertEqual(retry_service_job(native, jobs, "job-1"), retried)
        jobs.reconcile_job.assert_called_once_with("job-1", expected_version=7)
        self.assertEqual(jobs.retry.call_count, 2)
        # A reconciliation that recovered the publication is the answer.
        recovered = {"job_id": "job-1", "status": "done", "attempt": 2}
        jobs = mock.Mock(
            retry=mock.Mock(side_effect=StorageError("storage.job_reconciliation_required")),
            get=mock.Mock(side_effect=[{"job_id": "job-1", "reconciliation_required": True, "version": 7}, recovered]),
            reconcile_job=mock.Mock(return_value={"disposition": "publication_recovered"}))
        self.assertEqual(retry_service_job(native, jobs, "job-1"), recovered)
        self.assertEqual(jobs.retry.call_count, 1)

    def test_cockpit_retirement_hides_backlog_and_suppresses_failed_retry(self):
        csrf = {"Cookie": "agentos_csrf=retire1",
                "X-Agentos-Csrf": "retire1"}
        queued = self.service.queue_idea(
            "closed cockpit work", self.repo.as_posix(), "sam")
        job_id = self.jobs.submit(
            kind="plan_queued_idea",
            request={"idea_id": queued["id"], "engine": "stub"},
            meta={"idea_id": queued["id"]}, launch=False)
        self._fail_job(job_id, "planning.failed", "kept context")
        self.assertEqual(self.jobs.get(job_id)["status"], "error")

        status, _, body = self._request(
            f"/api/v1/backlog/{queued['id']}/retire", method="POST",
            body={"reason": "delivered", "actor": "operator"}, headers=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["payload"]["status"], "retired")
        self.assertNotIn(queued["id"], self._request("/api/v1/backlog")[2].decode())

        projected = next(job for job in json.loads(
            self._request("/api/v1/jobs")[2]) if job["job_id"] == job_id)
        self.assertFalse(projected["retry_available"])
        self.assertEqual(projected["retry_unavailable_reason"], "idea_retired")
        status, _, body = self._request(
            f"/api/v1/jobs/{job_id}/retry", method="POST", body={}, headers=csrf)
        self.assertEqual(status, 409)
        self.assertIn(b"planning.retry.idea_retired", body)
        self.assertEqual(self.jobs.get(job_id)["attempt"], 1)

    def test_agent_retire_route_auth_validation_and_provenance(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            queued = self.service.queue_idea(
                "closed agent work", self.repo.as_posix(), "sam")
            route = f"/api/agent/v1/backlog/{queued['id']}/retire"
            status, _, _ = self._request(
                route, method="POST", body={"reason": "delivered"})
            self.assertEqual(status, 401)
            status, _, body = self._request(
                route, method="POST", body={"reason": "   "},
                headers=self._agent_headers())
            self.assertEqual(status, 400)
            status, _, body = self._request(
                route, method="POST",
                body={"reason": "obsolete", "actor": "api-bot"},
                headers=self._agent_headers())
            self.assertEqual(status, 200)
            retired = json.loads(body)
            self.assertEqual(retired["provenance"]["creator"], "legacy-agent")
            self.assertEqual(retired["payload"]["retirement_reason"], "obsolete")
            status, _, body = self._request(
                route, method="POST", body={"reason": "again"},
                headers=self._agent_headers())
            self.assertEqual(status, 409)
            self.assertEqual(json.loads(body)["service_code"],
                             "idea.already_retired")
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_web_failed_job_card_uses_retry_projection(self):
        source = (Path(__file__).parent.parent / "agentos" / "web" /
                  "app.js").read_text("utf-8")
        self.assertIn("job.retry_available", source)
        self.assertIn("Idea closed · retry unavailable", source)
        self.assertIn("job.dismiss_available", source)
        self.assertIn("job-dismiss", source)
        self.assertIn("/dismiss", source)

    def _failed_job(self, code):
        job_id = self.jobs.submit(
            kind="new_idea",
            request={"idea_text": code, "repo_root": self.repo.as_posix(),
                     "engine": "stub"}, meta={"idea": code}, launch=False)
        self._fail_job(job_id, code, "durable error")
        return job_id

    def _fail_job(self, job_id, code, detail):
        """Settle a queued job's first attempt as an error, as a worker would."""
        store = self.jobs.store
        job = store.get(self.scope, self.project, job_id)
        claim = store.claim(self.scope, self.project, job_id,
                            expected_version=job["version"])
        store.finish(self.scope, self.project, job_id, claim["token"],
                     error_code=code, error_detail=detail)

    def test_cockpit_dismiss_route_is_csrf_protected_idempotent_and_durable(self):
        job_id = self._failed_job("queued_idea.not_found")
        route = f"/api/v1/jobs/{job_id}/dismiss"
        self.assertEqual(self._request(route, method="POST", body={})[0], 403)
        csrf = {"Cookie": "agentos_csrf=d1", "X-Agentos-Csrf": "d1"}
        self.assertEqual(self._request(route, method="POST", body={}, headers=csrf)[0], 200)
        self.assertEqual(self._request(route, method="POST", body={}, headers=csrf)[0], 200)
        listed = json.loads(self._request("/api/v1/jobs")[2])
        self.assertNotIn(job_id, [job["job_id"] for job in listed])
        detail = json.loads(self._request(f"/api/v1/jobs/{job_id}")[2])
        self.assertEqual(detail["request"]["idea_text"], "queued_idea.not_found")
        self.assertIsNotNone(detail["dismissed_at"])
        self.assertEqual(detail["attempt"], 1)

    def test_dismiss_action_split_and_ineligible_rejection(self):
        permanent = self._failed_job("queued_idea.already_planned")
        retryable = self._failed_job("oracle.turn_failed")
        interrupted = self._failed_job("planning.interrupted_restart")
        unspecified = self._failed_job("queued_idea.wrong_type")
        projected = {job["job_id"]: job for job in json.loads(
            self._request("/api/v1/jobs")[2])}
        self.assertEqual((projected[permanent]["retry_available"],
                          projected[permanent]["dismiss_available"]), (False, True))
        self.assertEqual((projected[retryable]["retry_available"],
                          projected[retryable]["dismiss_available"]), (True, False))
        for job_id in (interrupted, unspecified):
            self.assertEqual((projected[job_id]["retry_available"],
                              projected[job_id]["dismiss_available"]), (True, False))
        csrf = {"Cookie": "agentos_csrf=d2", "X-Agentos-Csrf": "d2"}
        status, _, _ = self._request(
            f"/api/v1/jobs/{retryable}/dismiss", method="POST", body={}, headers=csrf)
        self.assertEqual(status, 409)
        self.assertEqual(self.jobs.get(retryable)["attempt"], 1)

    def test_agent_dismiss_route_auth_unknown_and_success(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            job_id = self._failed_job("queued_idea.not_found")
            route = f"/api/agent/v1/jobs/{job_id}/dismiss"
            self.assertEqual(self._request(route, method="POST", body={})[0], 401)
            self.assertEqual(self._request(route, method="POST", body={},
                                           headers=self._agent_headers())[0], 200)
            missing = "/api/agent/v1/jobs/missing/dismiss"
            self.assertEqual(self._request(missing, method="POST", body={},
                                           headers=self._agent_headers())[0], 404)
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_jobs_and_activity_endpoints(self):
        status, _, body = self._request("/api/v1/jobs")
        self.assertEqual(status, 200)
        self.assertIsInstance(json.loads(body), list)
        status, _, body = self._request("/api/v1/activity")
        self.assertEqual(status, 200)
        entries = json.loads(body)
        self.assertIsInstance(entries, list)
        if entries:
            self.assertIn("creator", entries[0])
            self.assertIn("type", entries[0])

    # -- planning job projections ------------------------------------------

    def test_wrong_tailscale_identity_denied(self):
        status, _, _ = self._request(
            "/api/v1/missions",
            headers={"Tailscale-User-Login": "intruder@github"},
        )
        self.assertEqual(status, 403)
        status, _, _ = self._request(
            "/api/v1/missions",
            headers={"Tailscale-User-Login": "brian@github"},
        )
        self.assertEqual(status, 200)

    def test_agent_landing_records_route_stores_the_landing_hosts_record(self):
        from agentos.release_checks import RELEASE_RECORD_SCHEMA, landing_receipt_path
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            record = {"schema": RELEASE_RECORD_SCHEMA, "record_id": "c" * 32, "eligible": True, "push_exit_code": 0,
                      "binding": {"head_commit": "b" * 40, "tree": "composed-tree"},
                      "result": {"passed": True, "covered_checks": ["test_example"]}}
            status, _, body = self._request("/api/agent/v1/landing-records", method="POST",
                                            body={"record": record}, headers=self._agent_headers())
            self.assertIn(status, (200, 201), body)
            self.assertEqual(json.loads(body)["stored"], True)
            root = landing_receipt_path(self.service.state_root, "b" * 40).parent
            self.assertEqual(json.loads((root / "records" / ("c" * 32 + ".json")).read_text()), record)
            self.assertEqual(json.loads((root / "release-record.json").read_text())["record_id"], "c" * 32)
            status, _, body = self._request("/api/agent/v1/landing-records", method="POST",
                                            body={"record": {"schema": "other"}}, headers=self._agent_headers())
            self.assertEqual(status, 400, body)
            status, _, _ = self._request("/api/agent/v1/landing-records", method="POST", body={"record": record})
            self.assertEqual(status, 401)
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_debug_threads_returns_live_stacks(self):
        """The observability floor: the serve process must be able to name
        what every thread is doing (2026-07-28: three multi-hour incidents
        were undiagnosable because it could not)."""
        if type(self) is not ServerTest:
            self.skipTest("base fixture only; subclasses share class state")
        with mock.patch.dict(os.environ, {"AGENTOS_AGENT_TOKEN": "test-agent-token"}):
            status, _, body = self._request(
                "/api/agent/v1/debug/threads",
                headers={"Authorization": "Bearer test-agent-token"})
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertGreaterEqual(payload["thread_count"], 1)
            self.assertTrue(any(
                "test_server" in stack or "server.py" in stack
                for stack in payload["stacks"].values()))
            # Unauthorized callers get nothing.
            status, _, _ = self._request("/api/agent/v1/debug/threads")
            self.assertIn(status, (401, 503))

    def test_api_json_is_strict_even_with_hostile_payload_text(self):
        """Mobile contract: Swift's JSONDecoder is strict. Fields carrying
        engine output (control characters and all) must still serialize to
        RFC-valid JSON — every raw byte below 0x20 escaped on the wire."""
        if type(self) is not ServerTest:
            self.skipTest("base fixture only; subclasses share class state")
        # PostgreSQL text cannot hold NUL.
        hostile = "line\x01one\x1btwo\x07bell\ttab"
        view = self.service.new_idea(
            idea_text=hostile, repo_root=self.repo.as_posix(), engine="stub")
        mission_id = view["mission_id"]
        self._drive_to_running(mission_id)
        self.service._observe(
            mission_id, "FAILED", trigger="provider_failed",
            blocked=f"engine noise: {hostile}")
        with mock.patch.dict(os.environ, {"AGENTOS_AGENT_TOKEN": "test-agent-token"}):
            status, _, body = self._request(
                "/api/agent/v1/missions?limit=20",
                headers={"Authorization": "Bearer test-agent-token"})
        self.assertEqual(status, 200)
        raw = body if isinstance(body, bytes) else body.encode()
        bad = [b for b in raw if b < 0x20 and b not in (0x09, 0x0A, 0x0D)]
        self.assertEqual(bad, [])
        payload = json.loads(raw.decode("utf-8"))  # strict parse
        listed = {m["mission_id"] for m in payload["missions"]}
        self.assertIn(mission_id, listed)

    def test_agent_api_disabled_and_unauthorized(self):
        previous = os.environ.pop("AGENTOS_AGENT_TOKEN", None)
        try:
            status, _, body = self._request("/api/agent/v1/missions")
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(body)["error"], "agent_api_disabled")
            os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
            status, _, body = self._request("/api/agent/v1/missions")
            self.assertEqual(status, 401)
            self.assertEqual(json.loads(body)["error"], "unauthorized")
            status, _, _ = self._request(
                "/api/agent/v1/missions",
                headers={"Authorization": "Bearer wrong"})
            self.assertEqual(status, 401)
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_raw_shapes_and_csrf_exemption(self):
        # A native bearer request is authenticated by its token alone.
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            view = self.service.new_idea(
                idea_text="raw", repo_root=self.repo.as_posix(), engine="stub")
            mission_id = view["mission_id"]
            with mock.patch.object(
                    self.service, "show",
                    side_effect=AssertionError("summary requested a full report")):
                status, _, body = self._request(
                    f"/api/agent/v1/missions/{mission_id}?view=summary",
                    headers=self._agent_headers())
            self.assertEqual(status, 200)
            raw = json.loads(body)
            self.assertEqual(raw["view"], "summary")
            self.assertNotIn("mission", raw)
            self.assertNotIn("mission_node", raw)
            self.assertLess(len(body), 8000)
            invalid_status, _, invalid = self._request(
                f"/api/agent/v1/missions/{mission_id}?view=",
                headers=self._agent_headers())
            self.assertEqual(invalid_status, 400)
            self.assertEqual(json.loads(invalid)["error"], "invalid_view")
            status, _, body = self._request(
                raw["details_url"], headers=self._agent_headers())
            self.assertEqual(status, 200)
            raw = json.loads(body)
            self.assertEqual(raw["mission_node"]["payload"], raw["mission"])
            self.assertIn("digest", raw["mission_node"])
            self.assertIn("mission_digest", raw)
            default_status, _, default_body = self._request(
                f"/api/agent/v1/missions/{mission_id}",
                headers=self._agent_headers())
            self.assertEqual(default_status, 200)
            self.assertEqual(json.loads(default_body), raw)
            status, _, body = self._request(
                "/api/agent/v1/decisions", headers=self._agent_headers())
            self.assertEqual(status, 200)
            decisions = json.loads(body)
            selected = next(d for d in decisions if d["mission_id"] == mission_id)
            self.assertIn("payload", selected["decision"])
            self.assertIn("digest", selected["decision"])

            self._drive_to_running(mission_id)
            status, _, _ = self._request(
                f"/api/agent/v1/missions/{mission_id}/cancel", method="POST",
                body={}, headers=self._agent_headers(
                    **{"Idempotency-Key": "cancel-once"}))
            self.assertEqual(status, 200)  # no browser CSRF token
            status2, _, body2 = self._request(
                f"/api/agent/v1/missions/{mission_id}/cancel", method="POST",
                body={}, headers=self._agent_headers(
                    **{"Idempotency-Key": "cancel-once"}))
            self.assertEqual(status2, 200)  # replay, not a second conflicting cancel
            self.assertEqual(json.loads(body2)["state"], "CANCELLED")

        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_public_cancellation_closes_stuck_missions_with_durable_reason(self):
        def stuck_mission(state):
            mission_id = self.service.new_idea(
                idea_text=f"stuck {state}", repo_root=self.repo.as_posix(),
                engine="stub")["mission_id"]
            self._drive_to_running(mission_id)
            trigger = "provider_failed" if state == "FAILED" else "hard_violation"
            self.service._observe(
                mission_id, state, trigger=trigger, blocked="original failure")
            return mission_id

        def transitions(mission_id):
            return [node for _, node in self.graph.neighbors(
                mission_id, edge_type="produced", direction="out")
                if node.type == "Event"
                and node.payload.get("kind") == "workflow.transition"]

        csrf = {"Cookie": "agentos_csrf=cancel1",
                "X-Agentos-Csrf": "cancel1"}
        failed_id = stuck_mission("FAILED")
        successor_id = self.graph.put_node(
            "Mission", {"goal": "replacement"}, {"creator": "test"}).id
        cards = []
        for title in ("Choose recovery", "Resolve delivery"):
            decision = self.graph.put_node(
                "Decision", {"title": title, "options": ["continue", "stop"]},
                {"creator": "test", "mission": failed_id})
            self.graph.put_edge(decision.id, failed_id, "decides")
            cards.append(decision)
        status, _, body = self._request(
            f"/api/v1/missions/{failed_id}/cancel", method="POST",
            body={"reason": {
                      "tag": "owner_pivot",
                      "note": "Operator closed parked mission",
                  },
                  "superseded_by": f"  {successor_id}  "}, headers=csrf)
        self.assertEqual(status, 200)
        failed = json.loads(body)
        self.assertEqual(failed["state"], "CANCELLED")
        self.assertEqual(failed["displayed_state"], "SUPERSEDED")
        self.assertEqual(failed["superseded_by"], successor_id)
        self.assertEqual(failed["blocked_reason"], "Operator closed parked mission")
        failed_close = transitions(failed_id)[-1].payload
        self.assertEqual(failed_close["prior_state"], "FAILED")
        self.assertEqual(failed_close["state"], "CANCELLED")
        self.assertEqual(
            failed_close["detail"]["reason"], "Operator closed parked mission")
        self.assertEqual(failed_close["detail"]["superseded_by"], successor_id)
        self.assertEqual(failed_close["detail"]["respin_cause"], "owner_pivot")
        self.assertEqual(
            [node.id for _, node in self.graph.neighbors(
                successor_id, edge_type="supersedes", direction="out")],
            [failed_id])
        self.assertFalse(any(
            item["mission_id"] == failed_id
            for item in self.service.open_decisions()))
        for card in cards:
            answers = self.graph.neighbors(
                card.id, edge_type="answers", direction="in")
            self.assertEqual(len(answers), 1)
            self.assertEqual(answers[0][1].payload, {
                "choice": "withdrawn",
                "reason": "Operator closed parked mission",
                "approver": "agentos",
            })
        summary = next(item for item in self.service.list_missions()
                       if item["mission_id"] == failed_id)
        history = next(item for item in self.service.history()["results"]
                       if item["mission_id"] == failed_id)
        for projection in (summary, history):
            self.assertEqual(projection["displayed_state"], "SUPERSEDED")
            self.assertEqual(projection["superseded_by"], successor_id)

        # Restart/partial-completion safety: a new open card is retired, but
        # the committed transition, lineage, and prior Answers are not copied.
        late_card = self.graph.put_node(
            "Decision", {"title": "Late card", "options": ["ok"]},
            {"creator": "test", "mission": failed_id})
        self.graph.put_edge(late_card.id, failed_id, "decides")
        transition_ids = [node.id for node in transitions(failed_id)]
        self.service.close_out_stuck_mission(
            failed_id,
            reason={
                "tag": "owner_pivot",
                "note": "Operator closed parked mission",
            },
            superseded_by=successor_id)
        self.assertEqual(
            [node.id for node in transitions(failed_id)], transition_ids)
        self.assertEqual(len(self.graph.neighbors(
            successor_id, edge_type="supersedes", direction="out")), 1)
        self.assertEqual(len(self.graph.neighbors(
            late_card.id, edge_type="answers", direction="in")), 1)
        for card in cards:
            self.assertEqual(len(self.graph.neighbors(
                card.id, edge_type="answers", direction="in")), 1)

        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            recovery_id = stuck_mission("RECOVERY_REQUIRED")
            pr_reference = "https://github.com/btmerr/agent-os-v1/pull/123/"
            status, _, body = self._request(
                f"/api/agent/v1/missions/{recovery_id}/cancel", method="POST",
                body={"reason": {
                          "tag": "policy_block",
                          "note": "Recovery is no longer needed",
                      },
                      "superseded_by": pr_reference},
                headers=self._agent_headers())
            self.assertEqual(status, 200)
            recovery = json.loads(body)
            self.assertEqual(recovery["state"], "CANCELLED")
            self.assertEqual(recovery["blocked_reason"],
                             "Recovery is no longer needed")
            self.assertEqual(
                recovery["superseded_by"],
                "https://github.com/btmerr/agent-os-v1/pull/123")
            self.assertEqual(recovery["displayed_state"], "SUPERSEDED")
            recovery_close = transitions(recovery_id)[-1].payload
            self.assertEqual(recovery_close["prior_state"], "RECOVERY_REQUIRED")
            self.assertEqual(recovery_close["state"], "CANCELLED")
            self.assertEqual(recovery_close["detail"]["reason"],
                             "Recovery is no longer needed")
            self.assertEqual(
                recovery_close["detail"]["superseded_by"],
                "https://github.com/btmerr/agent-os-v1/pull/123")
            self.assertFalse(self.graph.neighbors(
                recovery_id, edge_type="supersedes", direction="both"))

            for state in ("FAILED", "RECOVERY_REQUIRED"):
                for invalid_reason in (None, 42, " \t "):
                    mission_id = stuck_mission(state)
                    before = self.service.show(mission_id)
                    before_transitions = transitions(mission_id)
                    request_body = ({} if invalid_reason is None
                                    else {"reason": invalid_reason})
                    status, _, body = self._request(
                        f"/api/agent/v1/missions/{mission_id}/cancel",
                        method="POST", body=request_body,
                        headers=self._agent_headers())
                    self.assertEqual(status, 409)
                    self.assertEqual(json.loads(body)["service_code"],
                                     "cancel.reason_required")
                    after = self.service.show(mission_id)
                    self.assertEqual(after["state"], before["state"])
                    self.assertEqual(after["blocked_reason"],
                                     before["blocked_reason"])
                    self.assertEqual([node.id for node in transitions(mission_id)],
                                     [node.id for node in before_transitions])

            for invalid_reference in ("not-a-reference", failed_id):
                mission_id = stuck_mission("FAILED")
                if invalid_reference == failed_id:
                    invalid_reference = mission_id
                decision = self.graph.put_node(
                    "Decision", {"title": "Still open", "options": ["ok"]},
                    {"creator": "test", "mission": mission_id})
                self.graph.put_edge(decision.id, mission_id, "decides")
                before_transitions = [node.id for node in transitions(mission_id)]
                status, _, body = self._request(
                    f"/api/agent/v1/missions/{mission_id}/cancel",
                    method="POST",
                    body={"reason": {"tag": "owner_pivot"},
                          "superseded_by": invalid_reference},
                    headers=self._agent_headers())
                self.assertEqual(status, 409)
                self.assertEqual(json.loads(body)["service_code"],
                                 "supersession.reference_invalid")
                self.assertEqual(self.service.show(mission_id)["state"], "FAILED")
                self.assertEqual(
                    [node.id for node in transitions(mission_id)],
                    before_transitions)
                self.assertFalse(self.graph.neighbors(
                    decision.id, edge_type="answers", direction="in"))

            cycle_old = stuck_mission("FAILED")
            cycle_successor = self.graph.put_node(
                "Mission", {"goal": "cycle successor"},
                {"creator": "test"}).id
            self.graph.put_edge(
                cycle_old, cycle_successor, "supersedes")
            before_transitions = [node.id for node in transitions(cycle_old)]
            status, _, body = self._request(
                f"/api/agent/v1/missions/{cycle_old}/cancel", method="POST",
                body={"reason": {"tag": "owner_pivot"},
                      "superseded_by": cycle_successor},
                headers=self._agent_headers())
            self.assertEqual(status, 409)
            self.assertEqual(json.loads(body)["service_code"],
                             "supersession.reference_invalid")
            self.assertEqual(
                [node.id for node in transitions(cycle_old)],
                before_transitions)
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_event_feed_after_cursor(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            view = self.service.new_idea(
                idea_text="events", repo_root=self.repo.as_posix(), engine="stub")
            mission_id = view["mission_id"]
            run = self.graph.put_node("Run", {"engine": "stub"}, {"creator": "test"})
            self.graph.put_edge(mission_id, run.id, "executed_as")
            first = self.graph.put_node("Event", {"kind": "first"}, {"creator": "test"})
            self.graph.put_edge(run.id, first.id, "produced")
            second = self.graph.put_node(
                "Event", {"kind": "second", "detail": {"raw": True}},
                {"creator": "test"})
            self.graph.put_edge(run.id, second.id, "produced")
            third = self.graph.put_node(
                "Event", {"kind": "second", "detail": {"page": 2}},
                {"creator": "test"})
            self.graph.put_edge(run.id, third.id, "produced")
            path = (
                f"/api/agent/v1/events?since={first.id}&limit=1"
                f"&mission_id={mission_id}&kind=second")
            with mock.patch.object(
                    self.graph, "nodes_of_type",
                    side_effect=AssertionError("Event history was materialized")):
                status, _, body = self._request(
                    path, headers=self._agent_headers())
            self.assertEqual(status, 200)
            page = json.loads(body)
            events = page["events"]
            self.assertEqual([entry["cursor"] for entry in events], [second.id])
            self.assertEqual(events[0]["mission_id"], mission_id)
            self.assertEqual(events[0]["event"]["payload"]["detail"], {"raw": True})
            self.assertEqual(page["pagination"], {
                "limit": 1, "returned": 1, "has_more": True,
                "next_cursor": second.id, "truncated": True,
            })

            status, _, body = self._request(
                path.replace(first.id, second.id),
                headers=self._agent_headers())
            self.assertEqual(status, 200)
            page = json.loads(body)
            self.assertEqual(
                [entry["cursor"] for entry in page["events"]], [third.id])
            self.assertEqual(page["pagination"]["next_cursor"], third.id)
            self.assertFalse(page["pagination"]["truncated"])
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_event_feed_empty_envelope_and_limit_validation(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            status, _, body = self._request(
                "/api/agent/v1/events?limit=0",
                headers=self._agent_headers())
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(body)["error"], "invalid_limit")

            cursor = "01ZZZZZZZZZZZZZZZZZZZZZZZZ"
            with mock.patch("agentos.server.EVENT_LONG_POLL_SECONDS", 0):
                status, _, body = self._request(
                    f"/api/agent/v1/events?since={cursor}",
                    headers=self._agent_headers())
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {
                "events": [],
                "pagination": {
                    "limit": 100, "returned": 0, "has_more": False,
                    "next_cursor": cursor, "truncated": False,
                },
            })
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_mission_stream_humanized_tail(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            view = self.service.new_idea(
                idea_text="stream", repo_root=self.repo.as_posix(), engine="stub")
            mission_id = view["mission_id"]
            status, _, body = self._request(
                f"/api/agent/v1/missions/{mission_id}/stream",
                headers=self._agent_headers())
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), [])  # no run yet

            run_dir = Path(self.tmp.name) / "agent-stream-run"
            run_dir.mkdir()
            (run_dir / "stdout").write_text("".join(
                json.dumps(event) + "\n" for event in (
                    {"type": "thread.started", RAW_STREAM_FIELD: "leak-me"},
                    {"type": "item.completed",
                     "item": {"type": "agent_message", "text": RENDERED_MESSAGE}},
                )))
            run = self.graph.put_node(
                "Run", {"engine": "codex", "run_dir": run_dir.as_posix()},
                {"creator": "test"})
            self._drive_to_running(mission_id, run_id=run.id)
            status, _, body = self._request(
                f"/api/agent/v1/missions/{mission_id}/stream",
                headers=self._agent_headers())
            self.assertEqual(status, 200)
            lines = json.loads(body)
            self.assertTrue(any(RENDERED_MESSAGE in line for line in lines),
                            lines)
            self.assertNotIn(RAW_STREAM_FIELD, body.decode())

            status, _, body = self._request(
                "/api/agent/v1/missions/nonexistent/stream",
                headers=self._agent_headers())
            self.assertEqual(status, 404)
            self.assertEqual(json.loads(body)["error"], "not_found")
            status, _, _ = self._request(
                f"/api/agent/v1/missions/{mission_id}/stream")
            self.assertEqual(status, 401)
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_backlog_raw_shape_and_post_replay(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            headers = self._agent_headers(**{"Idempotency-Key": "queue-once"})
            request = {"text": "agent later", "repo_root": self.repo.as_posix(),
                       "tags": ["api"], "actor": "robot"}
            status, _, first = self._request(
                "/api/agent/v1/backlog", method="POST", body=request,
                headers=headers)
            status2, _, second = self._request(
                "/api/agent/v1/backlog", method="POST", body=request,
                headers=headers)
            self.assertEqual((status, status2), (200, 200))
            self.assertEqual(first, second)
            node = json.loads(first)
            self.assertEqual(node["type"], "Idea")
            self.assertEqual(node["payload"]["status"], "queued")
            self.assertEqual(node["provenance"]["creator"], "legacy-agent")
            self.assertIn("digest", node)
            status, _, body = self._request(
                "/api/agent/v1/backlog", headers=self._agent_headers())
            listed = json.loads(body)
            self.assertEqual(sum(item["id"] == node["id"] for item in listed), 1)
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_idempotency_binds_route_and_canonical_body(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            headers = self._agent_headers(
                **{"Idempotency-Key": "bound-request-01"})
            first_body = {
                "text": "canonical request",
                "repo_root": self.repo.as_posix(),
                "tags": ["api"],
            }
            first = self._request(
                "/api/agent/v1/backlog", method="POST",
                body=first_body, headers=headers)
            reordered = self._request(
                "/api/agent/v1/backlog", method="POST",
                body={"tags": ["api"], "repo_root": self.repo.as_posix(),
                      "text": "canonical request"},
                headers=headers)
            changed = self._request(
                "/api/agent/v1/backlog", method="POST",
                body={**first_body, "text": "different request"},
                headers=headers)
            other_route = self._request(
                "/api/agent/v1/memories", method="POST",
                body=first_body, headers=headers)
            self.assertEqual(first[2], reordered[2])
            for response in (changed, other_route):
                self.assertEqual(response[0], 409)
                self.assertEqual(
                    json.loads(response[2])["error"],
                    "idempotency_key_conflict",
                )
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_work_create_is_idempotent_and_principal_attributed(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            headers = self._agent_headers(
                **{"Idempotency-Key": "native-work-create-once"})
            request = {
                "text": "Improve native Work creation",
                "repo_root": self.repo.as_posix(),
                "tags": ["ios", "ux"],
                "actor": "untrusted-body-actor",
            }
            before = len(self.service.graph.nodes_of_type(
                "Idea", limit=1000))
            status, _, first = self._request(
                "/api/agent/v1/work", method="POST", body=request,
                headers=headers)
            status2, _, second = self._request(
                "/api/agent/v1/work", method="POST", body=request,
                headers=headers)
            self.assertEqual((status, status2), (201, 201))
            self.assertEqual(first, second)
            created = json.loads(first)
            self.assertTrue(created["work_id"].startswith("idea-"))
            self.assertEqual(created["title"], request["text"])
            self.assertEqual(created["repository"]["root"], self.repo.as_posix())
            source = self.service.graph.require(created["source_ref"]["id"])
            self.assertEqual(source.provenance["creator"], "legacy-agent")
            self.assertEqual(
                len(self.service.graph.nodes_of_type("Idea", limit=1000)),
                before + 1)

            invalid_headers = self._agent_headers(
                **{"Idempotency-Key": "native-work-invalid"})
            status, _, invalid = self._request(
                "/api/agent/v1/work", method="POST",
                body={"text": "  ", "repo_root": self.repo.as_posix()},
                headers=invalid_headers)
            self.assertEqual((status, json.loads(invalid)["error"]),
                             (400, "invalid_request"))
            self.assertEqual(
                len(self.service.graph.nodes_of_type("Idea", limit=1000)),
                before + 1)
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_work_revision_supports_native_canvas_persistence(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            create_status, _, create_body = self._request(
                "/api/agent/v1/work", method="POST",
                body={"text": "Arrange the native Canvas",
                      "repo_root": self.repo.as_posix()},
                headers=self._agent_headers(
                    **{"Idempotency-Key": "native-canvas-create"}))
            self.assertEqual(create_status, 201)
            created = json.loads(create_body)
            route = f"/api/agent/v1/work/{created['work_id']}/revisions"
            request = {
                "base_revision_digest": created["revision"]["digest"],
                "actor": "untrusted-body-actor",
                "content": {"canvas": {
                    "view": "canvas",
                    "items": [{"id": "section-0", "x": 84, "y": 64}],
                }},
            }
            status, _, body = self._request(
                route, method="POST", body=request,
                headers=self._agent_headers(
                    **{"Idempotency-Key": "native-canvas-save"}))
            self.assertEqual(status, 201)
            revised = json.loads(body)
            self.assertEqual(revised["content"]["canvas"],
                             request["content"]["canvas"])
            self.assertEqual(revised["revision"]["number"], 2)
            source = self.service.graph.require(revised["source_ref"]["id"])
            # A native revision records the authenticated principal's id.
            self.assertEqual(source.provenance["creator"], str(self.agent_principal))

            status, _, stale = self._request(
                route, method="POST", body=request,
                headers=self._agent_headers(
                    **{"Idempotency-Key": "native-canvas-stale"}))
            self.assertEqual(status, 409)
            self.assertEqual(json.loads(stale)["error"],
                             "work.revision_conflict")
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_idempotency_key_cannot_collide_with_control_flow(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            response = self._request(
                "/api/agent/v1/backlog", method="POST",
                body={"text": "literal handled key",
                      "repo_root": self.repo.as_posix()},
                headers=self._agent_headers(
                    **{"Idempotency-Key": "handled"}))
            self.assertEqual(response[0], 200)
            created = json.loads(response[2])
            self.assertEqual(created["payload"]["text"], "literal handled key")
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_rejects_present_but_empty_idempotency_key(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            response = self._request(
                "/api/agent/v1/backlog", method="POST",
                body={"text": "must not execute",
                      "repo_root": self.repo.as_posix()},
                headers=self._agent_headers(**{"Idempotency-Key": ""}))
            self.assertEqual(response[0], 400)
            self.assertEqual(
                json.loads(response[2])["error"],
                "invalid_idempotency_key",
            )
            self.assertNotIn(
                "must not execute",
                [idea.get("text") for idea in self.service.queued_ideas()],
            )
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_concurrent_follower_replays_one_mutation(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        started = threading.Event()
        release = threading.Event()
        calls = []
        original = MissionService.queue_idea

        def blocked(*args, **kwargs):
            calls.append(1)
            started.set()
            release.wait(timeout=5)
            return original(*args, **kwargs)

        try:
            headers = self._agent_headers(
                **{"Idempotency-Key": "concurrent-http-01"})
            body = {"text": "one concurrent mutation",
                    "repo_root": self.repo.as_posix()}
            responses = []
            # The native server calls the request's own composed service.
            with mock.patch.object(
                    MissionService, "queue_idea", autospec=True, side_effect=blocked):
                leader = threading.Thread(target=lambda: responses.append(
                    self._request("/api/agent/v1/backlog", method="POST",
                                  body=body, headers=headers)))
                follower = threading.Thread(target=lambda: responses.append(
                    self._request("/api/agent/v1/backlog", method="POST",
                                  body=body, headers=headers)))
                leader.start()
                self.assertTrue(started.wait(load_scaled(10)))
                follower.start()
                time.sleep(0.05)
                release.set()
                leader.join(timeout=5)
                follower.join(timeout=5)
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(responses), 2)
            self.assertEqual(responses[0][0], 200)
            self.assertEqual(responses[0][2], responses[1][2])
        finally:
            release.set()
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_idea_forwards_phase_mix_to_durable_job(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            status, _, body = self._request(
                "/api/agent/v1/ideas", method="POST",
                body={"text": "mixed agent idea", "repo_root": self.repo.as_posix(),
                      "engine": "stub", "execution_engine": "stub",
                      "review_engine": "reviewer", "role": "reviewer"},
                headers=self._agent_headers())
            self.assertEqual(status, 200)
            job_id = json.loads(body)["job_id"]
            request = self.jobs.get(job_id)["request"]
            self.assertEqual(request["execution_engine"], "stub")
            self.assertEqual(request["review_engine"], "reviewer")
            self.assertEqual(request["role"], "reviewer")
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous


if __name__ == "__main__":
    unittest.main()


class FontRouteTest(ServerTest):
    def test_commit_mono_served_with_font_type(self):
        status, headers, body = self._request("/fonts/CommitMono-400.woff2")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "font/woff2")
        self.assertEqual(body[:4], b"wOF2")

    def test_fonts_route_rejects_traversal_shapes(self):
        status, _, _ = self._request("/fonts/../graph.sqlite3")
        self.assertIn(status, (400, 404))


class MissionCollectionHTTPTest(ServerTest):
    """The paginated collection envelope and its validation errors over HTTP."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._bound_roots = set()

    def _seed_missions(self, count):
        # Created now, in order, so this batch is the newest in the shared
        # project regardless of other tests' missions.
        from agentos.ids import ulid
        from agentos.storage.workflow import WorkflowStore
        workflow = WorkflowStore(self.graph.database)
        nodes = []
        for i in range(count):
            mission_id = ulid()
            workflow.create(self.scope, self.project, mission_id=mission_id,
                            goal=f"httppage {i}", key=mission_id, mission_payload={
                                "goal": f"httppage {i}", "engine": "codex",
                                "repository": {"root": f"/r{i}", "slug": f"acme/r{i}"}})
            nodes.append(mission_id)
            # The native server serves a repository only once it is enrolled.
            if f"/r{i}" not in self._bound_roots:
                self.identities.bind_checkout(
                    self.scope.workspace, self.service.registry.host, f"/r{i}", self.project)
                self._bound_roots.add(f"/r{i}")
        return nodes

    def test_web_collection_is_a_bounded_envelope(self):
        self._seed_missions(60)
        status, _, body = self._request("/api/v1/missions")
        self.assertEqual(status, 200)
        page = json.loads(body)
        self.assertEqual(set(page), {"missions", "integrity", "pagination"})
        self.assertLessEqual(len(page["missions"]), 50)
        self.assertEqual(page["pagination"]["limit"], 50)
        self.assertTrue(page["pagination"]["has_more"])
        self.assertIn("chain_healthy", page["integrity"])

    def test_web_collection_pages_over_cursor(self):
        seeded = set(self._seed_missions(60))
        seen, cursor, guard = [], None, 0
        while guard < 20:
            guard += 1
            path = "/api/v1/missions?limit=25"
            if cursor:
                path += f"&cursor={urllib.parse.quote(cursor)}"
            status, _, body = self._request(path)
            self.assertEqual(status, 200)
            page = json.loads(body)
            self.assertLessEqual(len(page["missions"]), 25)
            seen.extend(m["mission_id"] for m in page["missions"])
            if not page["pagination"]["has_more"]:
                break
            cursor = page["pagination"]["next_cursor"]
        self.assertEqual(len(seen), len(set(seen)), "no mission repeated")
        self.assertTrue(seeded <= set(seen), "every seeded mission reachable")

    def test_agent_collection_can_page_one_complete_repository(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            self._seed_missions(6)
            root = "/r3"
            status, _, body = self._request(
                "/api/agent/v1/missions?projection=compact&limit=2"
                f"&repo_root={urllib.parse.quote(root, safe='')}",
                headers=self._agent_headers())
            self.assertEqual(status, 200)
            page = json.loads(body)
            self.assertEqual(page["pagination"]["total"], 1)
            self.assertEqual(page["pagination"]["returned"], 1)
            self.assertFalse(page["pagination"]["has_more"])
            self.assertEqual(
                page["missions"][0]["repository"]["root"], root)
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_web_collection_rejects_bad_limit_and_cursor(self):
        status, _, body = self._request("/api/v1/missions?limit=101")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "mission_page.limit_invalid")
        status, _, body = self._request("/api/v1/missions?limit=0")
        self.assertEqual(status, 400)
        status, _, body = self._request("/api/v1/missions?cursor=not-a-cursor")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "mission_page.cursor_invalid")

    def test_agent_collection_shares_envelope_and_validation(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            self._seed_missions(60)
            status, _, body = self._request(
                "/api/agent/v1/missions", headers=self._agent_headers())
            self.assertEqual(status, 200)
            page = json.loads(body)
            self.assertEqual(set(page), {"missions", "integrity", "pagination"})
            self.assertLessEqual(len(page["missions"]), 50)
            # A summary row, not the full-detail object.
            row = page["missions"][0]
            self.assertNotIn("mission", row)
            self.assertNotIn("mission_node", row)
            status, _, body = self._request(
                "/api/agent/v1/missions?limit=500",
                headers=self._agent_headers())
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(body)["error"],
                             "mission_page.limit_invalid")
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_compact_missions_are_bounded_and_validated(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            long_goal = "long device text " * 300
            self.service.transports["stub"].turns[:0] = [
                proposal(goal=f"mission {index} {long_goal}")
                for index in range(20)
            ]
            mission_ids = []
            for index in range(20):
                view = self.service.new_idea(
                    idea_text=f"mission {index}",
                    repo_root=self.repo.as_posix(), engine="stub")
                mission_ids.append(view["mission_id"])
            # Created last, these missions are already the newest in the project.
            headers = self._agent_headers()
            status, _, default_body = self._request(
                "/api/agent/v1/missions?limit=20", headers=headers)
            self.assertEqual(status, 200)
            status, _, compact_body = self._request(
                "/api/agent/v1/missions?projection=compact&limit=20",
                headers=headers)
            self.assertEqual(status, 200)
            compact = json.loads(compact_body)
            self.assertEqual(set(compact), {"missions", "integrity", "pagination"})
            self.assertLessEqual(len(compact["missions"]), 20)
            self.assertTrue(all(
                len(row["goal"] or "") <= 160 for row in compact["missions"]))
            # The product requirement is material weak-link relief, not a
            # brittle encoding ratio. Compact must cut at least half the bytes.
            self.assertLess(len(compact_body), len(default_body) * .5)
            status, _, body = self._request(
                "/api/agent/v1/missions?projection=wide", headers=headers)
            self.assertEqual(status, 400)
            self.assertEqual(
                json.loads(body)["error"], "mission_page.projection_invalid")
            status, _, execution_body = self._request(
                "/api/agent/v1/missions?projection=execution&limit=20",
                headers=headers)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(execution_body)["projection"], "execution")
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_agent_burn_is_authenticated_read_only_and_doctor_defers_chain(self):
        previous = os.environ.get("AGENTOS_AGENT_TOKEN")
        os.environ["AGENTOS_AGENT_TOKEN"] = "test-agent-token"
        try:
            before = self.graph.project_mutation_token()
            # The native server answers burn from a background observation
            # that the first read starts; it is 503 until that publishes.
            def published():
                response = self._request(
                    "/api/agent/v1/burn", headers=self._agent_headers())
                warming = (response[0] == 503
                           and json.loads(response[2]).get("state") == "warming")
                return None if warming else response

            status, _, body = wait_until(
                published, interval=0.25, describe="the usage observation to publish")
            self.assertEqual(status, 200, body)
            burn = json.loads(body)
            self.assertIn("engines", burn)
            after = self.graph.project_mutation_token()
            self.assertEqual(after, before)
            status, _, _ = self._request("/api/agent/v1/burn")
            self.assertEqual(status, 401)

            # Deferral is proven if the request returns without serving the
            # mocked verify_integrity sleep. Sleep 30s with a 20s bound keeps
            # the two outcomes unambiguous on a loaded gate host (sleep 2 with a
            # 1s bound measured 2.05s under load and redded a deploy).
            with mock.patch.object(
                    self.graph, "verify_integrity",
                    side_effect=lambda: time.sleep(30)):
                started = time.monotonic()
                status, _, body = self._request(
                    "/api/agent/v1/doctor", headers=self._agent_headers())
                elapsed = time.monotonic() - started
            self.assertEqual(status, 200)
            report = json.loads(body)
            self.assertLess(elapsed, 20)
            self.assertTrue(report["integrity_deferred"])
            self.assertEqual(report["chain"]["status"], "deferred")
            for field in ("version", "executables", "graph_db",
                          "github_quota", "hosts", "engine_capabilities",
                          "engine_auth"):
                self.assertIn(field, report)
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_AGENT_TOKEN", None)
            else:
                os.environ["AGENTOS_AGENT_TOKEN"] = previous

    def test_ios_sources_use_bounded_reads_without_retired_screens(self):
        # The Graph and System tabs were retired with the 2026-07 redesign
        # (corpus/design/retired/ios-redesign-handoff.md); bounded mission reads remain the contract.
        screens = Path(__file__).parents[1] / "apps/ios/AgentOS/Screens"
        self.assertFalse((screens / "GraphView.swift").exists(),
                         "GraphView is a retired surface")
        self.assertFalse((screens / "SystemView.swift").exists(),
                         "SystemView is a retired surface")
        store = (Path(__file__).parents[1] /
                 "apps/ios/AgentOS/Store/AppStore.swift").read_text()
        self.assertIn('"projection": "compact"', store)
        self.assertIn('"limit": "20"', store)
        self.assertNotIn('missions?projection=', store)
        self.assertIn('client.get("doctor")', store)
        self.assertIn('client.get("burn")', store)
        self.assertIn("async let doctorFetch", store)
        self.assertIn('report = .object(["usage": usage])', store)

    def test_detail_route_still_returns_full_mission(self):
        view = self.service.new_idea(
            idea_text="detail", repo_root=self.repo.as_posix(), engine="stub")
        mission_id = view["mission_id"]
        status, _, body = self._request(f"/api/v1/missions/{mission_id}")
        self.assertEqual(status, 200)
        detail = json.loads(body)
        # The complete-detail route keeps its heavy fields.
        self.assertIn("mission", detail)
        self.assertIn("events", detail)


class InfraStatusHTTPTest(ServerTest):
    """/status page + /api/v1/infra-status: the watchdog-fed health surface."""

    def test_status_page_serves(self):
        status, headers, body = self._request("/status")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn(b"Agent OS status", body)

    def test_infra_status_without_watchdog_tick_is_explicit(self):
        status, _, body = self._request("/api/v1/infra-status")
        self.assertEqual(status, 200)
        report = json.loads(body)
        self.assertIsNone(report["watchdog"])
        self.assertIsNone(report["watchdog_age_seconds"])
        self.assertIn("deploy", report)
        self.assertIn("worker", report)
        self.assertEqual(report["incidents"], [])

    def test_infra_status_lists_open_incidents_from_the_spool(self):
        from agentos import incidents
        incidents.record(self.service.state_root, component="driver_advance", cause="QueryCanceled",
                         detail="canceling statement", mission_id="m-1")
        self.addCleanup(shutil.rmtree, Path(self.service.state_root) / "incidents", True)
        status, _, body = self._request("/api/v1/infra-status")
        self.assertEqual(status, 200)
        (row,) = json.loads(body)["incidents"]
        self.assertEqual((row["component"], row["cause"], row["count"], row["last_mission_id"]),
                         ("driver_advance", "QueryCanceled", 1, "m-1"))

    def test_infra_status_merges_watchdog_deploy_and_worker_state(self):
        state_root = Path(self.service.state_root)
        watchdog_dir = state_root / "infra-watchdog"
        watchdog_dir.mkdir(exist_ok=True)
        (watchdog_dir / "status.json").write_text(json.dumps({
            "schema": "agentos.infra-watchdog-status.v1",
            "at": time.time() - 30,
            "findings": {"serve_readiness": None,
                         "main_red_parked": "main parked red 45 min on abc"},
            "context": {"gate_running": True, "origin_main_tip": "abc123456"},
        }))
        (state_root / "continuous-deploy.json").write_text(json.dumps({
            "deployed_commit": "d" * 40,
            "failed_candidate": {"commit": "e" * 40,
                                 "failed_at": time.time() - 600,
                                 "detail": "gate exited 1"},
        }))
        (state_root / "worker-heartbeat.json").write_text(json.dumps({
            "pid": 4242, "at": time.time() - 5,
            "verifying_reviewing": ["01MISSION"],
        }))
        try:
            status, _, body = self._request("/api/v1/infra-status")
            self.assertEqual(status, 200)
            report = json.loads(body)
            self.assertEqual(
                report["watchdog"]["findings"]["main_red_parked"],
                "main parked red 45 min on abc")
            self.assertLess(report["watchdog_age_seconds"], 120)
            self.assertEqual(report["deploy"]["deployed_commit"], "d" * 40)
            self.assertGreater(report["deploy"]["failed_age_seconds"], 500)
            self.assertEqual(report["worker"]["pid"], 4242)
            self.assertEqual(
                report["worker"]["verifying_reviewing"], ["01MISSION"])
        finally:
            (watchdog_dir / "status.json").unlink()
            (state_root / "continuous-deploy.json").unlink()
            (state_root / "worker-heartbeat.json").unlink()


class PulseHTTPTest(ServerTest):
    """The operator Pulse exposes the validated private report projection."""

    def test_pulse_api_reports_missing_snapshot_without_scanning_graph(self):
        status, _, body = self._request("/api/v1/pulse")
        self.assertEqual(status, 200)
        value = json.loads(body)
        self.assertEqual(value["schema"], "agentos-pulse.v1")
        self.assertEqual(value["status"], "unavailable")
        self.assertEqual(value["reason"], "no_report")


class CompactMissionDetailTest(unittest.TestCase):
    def test_summary_excludes_large_evidence_without_mutating_full_detail(self):
        from agentos.mission_queries import compact_mission_detail
        detail = {
            "mission_id": "m1", "state": "RECOVERY_REQUIRED", "run_id": "r1",
            "goal": "g" * 10000, "blocked_reason": "b" * 10000,
            "mission": {"context": "x" * 1000000},
            "recovery_hint": {"recommended_action": "retry_pipeline",
                              "reason": "r" * 10000, "evidence": "x" * 1000000},
        }
        before = json.dumps(detail)
        summary = compact_mission_detail(detail)
        self.assertLess(len(json.dumps(summary)), 8000)
        self.assertNotIn("mission", summary)
        self.assertEqual(summary["state"], "RECOVERY_REQUIRED")
        self.assertEqual(summary["recovery_hint"]["recommended_action"], "retry_pipeline")
        self.assertTrue(summary["details_url"].endswith("?view=full"))
        self.assertEqual(json.dumps(detail), before)


class NotificationActionCapabilityRouteTest(NativeGraphCase):
    """POST /act/<nonce>: method, replay, expiry, stale state, wrong choice,
    and concurrency — exercised through the real HTTP surface, before the
    identity/CSRF gates, exactly as a notification tap would reach it."""

    def setUp(self):
        super().setUp()
        from agentos.storage.runtime import http_authority
        from agentos.storage.service_jobs import ServiceJobs
        self.service = self.make_service()
        self.identities.bind_checkout(
            self.scope.workspace,
            self.service._native_launch_reconcile.__self__.capacity_store.host,
            f"/fixture/{self.project}", self.project)
        self.graph.runtime_config = {"browser_login": "brian@github"}
        jobs = ServiceJobs(self.service)
        self.addCleanup(jobs.close)
        with mock.patch("agentos.server._served_build", return_value={}):
            handler = make_handler(self.service, jobs, ts_identity="brian@github",
                                   **http_authority(self.graph))
        self.addCleanup(handler.close_contexts)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.enterContext(mock.patch("agentos.server._wake_brain"))

    def _request(self, path, *, method="GET", body=None, headers=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers or {},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, dict(error.headers), error.read()

    def _enable_switch(self) -> None:
        original = policy_api.get_bool
        patcher = mock.patch(
            "agentos.policy.get_bool",
            side_effect=lambda key, *args, **kwargs: (
                True if key == "notify.safe_notification_actions"
                else original(key, *args, **kwargs)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _interrupted_pipeline_recovery(self, label="interrupted-build"):
        from tools.postgres_pipeline_restart_proof import create
        row = create(self.service, label)
        decision, _ = self.service.delivery._pipeline_recovery_decision(row, observed_at=0)
        return row["mission_id"], row["run_id"], decision

    def _mint(self, decision, *, choice="defer", channel="ntfy", now=None):
        return attention.mint_notification_action_capability(
            self.graph, None, decision=decision, choice=choice, channel=channel,
            actor="brian", now=now if now is not None else time.time())

    def _answers(self, decision):
        return self.graph.neighbors(
            decision.id, edge_type="answers", direction="in")

    def test_disabled_switch_refuses_even_a_valid_nonce(self):
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision)
        self.assertIsNotNone(nonce)
        status, _, body = self._request(f"/act/{nonce}", method="POST")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["outcome"], "disabled")
        self.assertEqual(len(self._answers(decision)), 0)

    def test_get_request_never_consumes_and_the_nonce_stays_usable(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision)
        status, _, _ = self._request(f"/act/{nonce}", method="GET")
        self.assertNotEqual(status, 200)
        self.assertEqual(len(self._answers(decision)), 0)
        status, _, body = self._request(f"/act/{nonce}", method="POST")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["outcome"], "consumed")

    def test_empty_body_answers_with_the_nonce_bound_choice_no_csrf_needed(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision, choice="defer")
        # No Cookie/X-Agentos-Csrf headers: the nonce is the sole authority.
        status, _, body = self._request(f"/act/{nonce}", method="POST")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["outcome"], "consumed")
        answers = self._answers(decision)
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0][1].payload["choice"], "defer")

    def test_replay_returns_current_result_without_a_second_answer(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision)
        status1, _, body1 = self._request(f"/act/{nonce}", method="POST")
        self.assertEqual(status1, 200)
        self.assertEqual(json.loads(body1)["outcome"], "consumed")
        status2, _, body2 = self._request(f"/act/{nonce}", method="POST")
        self.assertEqual(status2, 200)
        parsed2 = json.loads(body2)
        self.assertEqual(parsed2["outcome"], "replayed")
        self.assertIn("result", parsed2)
        self.assertEqual(len(self._answers(decision)), 1)

    def test_expired_returns_an_explicit_expiry_result(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision, now=time.time() - 20 * 60)
        status, _, body = self._request(f"/act/{nonce}", method="POST")
        self.assertEqual(status, 410)
        self.assertEqual(json.loads(body)["outcome"], "expired")
        self.assertEqual(len(self._answers(decision)), 0)

    def test_wrong_choice_refuses(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision, choice="defer")
        status, _, body = self._request(
            f"/act/{nonce}", method="POST", body={"choice": "resume"})
        self.assertEqual(status, 422)
        self.assertEqual(json.loads(body)["outcome"], "wrong_choice")
        self.assertEqual(len(self._answers(decision)), 0)

    def test_already_answered_through_the_app_refuses(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision, choice="defer")
        self.service.answer_decision(
            decision_id=decision.id, choice="defer", approver="brian")
        status, _, body = self._request(f"/act/{nonce}", method="POST")
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["outcome"], "already_answered")
        self.assertEqual(len(self._answers(decision)), 1)

    def test_unknown_nonce_refuses(self):
        self._enable_switch()
        status, _, body = self._request("/act/not-a-real-nonce", method="POST")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["outcome"], "unknown")

    def test_concurrent_taps_create_only_one_answer(self):
        self._enable_switch()
        _, _, decision = self._interrupted_pipeline_recovery()
        nonce = self._mint(decision, choice="defer")
        results: list[tuple[int, str]] = []
        results_lock = threading.Lock()
        barrier = threading.Barrier(2)

        def tap():
            barrier.wait(timeout=5)
            status, _, body = self._request(f"/act/{nonce}", method="POST")
            with results_lock:
                results.append((status, json.loads(body)["outcome"]))

        threads = [threading.Thread(target=tap) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(len(results), 2)
        self.assertIn((200, "consumed"), results)
        # The other tap either replays the settled one (200) or meets its
        # reservation still in flight (409). Neither answers again.
        other = [result for result in results if result != (200, "consumed")]
        self.assertIn(other[0], {(200, "replayed"), (409, "ambiguous")})
        self.assertEqual(len(self._answers(decision)), 1)


def load_tests(loader, tests, pattern):
    """Each class contributes only the tests it DEFINES.

    ServerTest is both the shared fixture and a 53-test suite; its three
    subclasses inherit every one of those methods, so default discovery ran
    the base suite four times over (159 redundant executions per gate run,
    and every brittle base test got three extra chances to flake under a
    different class name — the f19d53c red was exactly such a duplicate).
    No subclass alters the fixture, so the re-runs proved nothing.
    """
    suite = unittest.TestSuite()
    for candidate in list(globals().values()):
        if (isinstance(candidate, type)
                and issubclass(candidate, unittest.TestCase)):
            suite.addTests(
                candidate(name)
                for name in loader.getTestCaseNames(candidate)
                if name in candidate.__dict__
            )
    return suite


class QuietHandleErrorTest(unittest.TestCase):
    """Client hang-ups never print a traceback; anything else still does."""

    def _raise_and_handle(self, error):
        from agentos import server as server_module
        with mock.patch.object(server_module.ThreadingHTTPServer,
                               "handle_error") as delegate:
            try:
                raise error
            except type(error):
                server_module._quiet_handle_error(object(), None, ("127.0.0.1", 1))
        return delegate

    def test_connection_reset_is_swallowed(self):
        self.assertFalse(self._raise_and_handle(ConnectionResetError()).called)
        self.assertFalse(self._raise_and_handle(BrokenPipeError()).called)

    def test_other_errors_still_reach_the_default_handler(self):
        self.assertTrue(self._raise_and_handle(ValueError("boom")).called)


class DriverConcurrencyTest(unittest.TestCase):
    """2026-10-30: inline polling made finished remote runs wait 63 and 78
    minutes behind other Builds' verification, review and delivery."""

    def setUp(self):
        from agentos.server import Driver
        self.release, self.started, lock = threading.Event(), [], threading.Lock()
        test = self

        class Service:
            def _mission_row(self, mission_id):
                return {"run_id": f"run-{mission_id}"}

            def poll(self, *, mission_id):
                with lock:
                    test.started.append(mission_id)
                test.release.wait(10)

        self.driver = Driver(Service(), interval=0)
        self.addCleanup(self.release.set)
        self.views = [{"mission_id": name, "state": "RUNNING"} for name in ("newest", "middle", "oldest")]
        self.views.append({"mission_id": "draft", "state": "DRAFT_READY"})

    def advance(self, limit):
        with mock.patch("agentos.policy.get_int", return_value=limit):
            return self.driver._advance_concurrently(self.views)

    def settle(self, count):
        wait_until(lambda: len(self.started) >= count, describe=f"{count} advancing missions")
        self.assertEqual(len(self.started), count, self.started)

    def finish(self):
        self.release.set()
        for thread in list(self.driver._advancing.values()):
            thread.join(5)
        self.release.clear()

    def test_the_default_keeps_every_running_mission_inline(self):
        self.assertIs(self.advance(1), self.views)
        self.assertEqual(self.started, [])

    def test_above_one_advances_the_longest_waiting_first_once_each(self):
        self.assertEqual([view["mission_id"] for view in self.advance(2)], ["draft"])
        self.settle(2)
        self.assertEqual(sorted(self.started), ["middle", "oldest"], "oldest-updated first")
        self.advance(2)
        self.assertEqual(len(self.started), 2, "never a second advance of a live one")
        self.finish()
        self.advance(2)
        self.settle(4)
        self.assertEqual(set(self.started[2:]), {"newest", "oldest"},
                         "the one never advanced, then the one advanced longest ago")

    def test_failed_poll_recovers_once_with_the_run_read_before_poll(self):
        self.check_failed_poll()

    def test_failed_recovery_is_logged_and_swallowed_without_another_poll(self):
        self.check_failed_poll(recovery_error=RuntimeError("recovery failed"))

    def check_failed_poll(self, *, recovery_error=None):
        row = {"run_id": "original-run"}
        self.views = [{"mission_id": "failed", "state": "RUNNING"}]
        service = mock.Mock(spec=MissionService)
        service._mission_row.side_effect = lambda mission_id: dict(row)
        error = ValueError("advance failed")

        def poll(*, mission_id):
            service._mission_row.assert_called_once_with(mission_id)
            row["state"] = "VERIFYING"
            row["run_id"] = "replacement-run"
            raise error

        service.poll.side_effect = poll
        service.recover_failed_advance.side_effect = recovery_error
        self.driver.service = service
        with mock.patch("agentos.server.traceback.print_exc") as logged:
            self.assertEqual(self.advance(2), [])
            thread = self.driver._advancing["failed"]
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.views[0]["state"] = row["state"]
            self.assertEqual(self.advance(2), self.views)
        service.poll.assert_called_once_with(mission_id="failed")
        service._mission_row.assert_called_once_with("failed")
        service.recover_failed_advance.assert_called_once_with("failed", "original-run", error)
        self.assertEqual(logged.call_count, int(recovery_error is not None))
