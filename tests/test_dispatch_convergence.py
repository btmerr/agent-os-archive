"""Regression coverage for APPROVED dispatch convergence and admission races."""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from agentos import transitions as tr
from agentos.backup import resolve_mirror
from agentos.doctor import diagnose
from agentos.ids import ulid, utc_now
from agentos.runner.worktrees import WorktreeError
from agentos.server import Driver
from agentos.service import MissionService, ServiceError
from agentos.storage import remote_health
from agentos.storage.launch_reservations import epoch
from agentos.storage.project_graph import ProjectGraph
from agentos.workflow import EFFECT_DISPATCH_QUEUED, effect_intents
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

try:
    from support import copy_repository_fixture
    from test_service_loop import APPROVE_REVIEW, StubEngine, StubOracle, proposal
except ImportError:  # package-qualified unittest invocation
    from tests.support import copy_repository_fixture
    from tests.test_service_loop import (
        APPROVE_REVIEW, StubEngine, StubOracle, proposal,
    )


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class DispatchConvergenceTest(NativeGraphCase):
    def setUp(self):
        from agentos.engine_health import record_planning_schema_event

        super().setUp()
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link, so an
        # unresolved checkout binding never matches it.
        self.repo = self.root.resolve() / "repo"
        copy_repository_fixture(self.repo)
        self.state_root = self.root / "state"
        self.state_root.mkdir()
        self.service = self.make_service(
            oracle_transports={
                "stub": StubOracle("stub", [proposal(), proposal()]),
                "reviewer": StubOracle("reviewer", [APPROVE_REVIEW]),
            },
            engines={"stub": StubEngine("true")}, engine_slots={"stub": 1},
        )
        self.host = self.service.registry.host
        self.identities.bind_checkout(
            self.scope.workspace, self.host, self.repo.as_posix(), self.project)
        record_planning_schema_event(self.graph, "stub", passed=True)
        # No backup mirror: the default resolves to this host's real mirror,
        # and the health report then hashes every file of its newest backup.
        self.no_mirror = resolve_mirror(env={}, home=self.root / "no-home")

    def approved(self):
        view = self.service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub")
        self.service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        return view["mission_id"]

    def wait_for_run(self, mission_id):
        run_id = self.service.show(mission_id)["run_id"]
        handle = self.service.registry.get(run_id)
        self.assertIsNotNone(handle)
        self.assertEqual(handle.wait(timeout_seconds=10)["status"], "succeeded")

    def _insert_ghost_claim(self, *, mission_id="ghost-mission",
                             engine_id="stub"):
        """Simulate a second process's still-live launch claim occupying the
        sole engine slot, the way AR-9 cross-process hardening observes one:
        an unreleased native capacity claim on this host whose lease has not
        run out, for a mission with no `missions` row, in an unrelated
        project so only the engine slot is contended."""
        workspace, project = self.scope.workspace, self.private
        ProjectGraph(self.database, self.scope, project).put_node(
            "Event", {"kind": "fixture.ghost_mission"}, {"creator": "test"},
            node_id=mission_id)
        reservation = f"ghost-{ulid().lower()}"
        position = self.admin.execute(
            "SELECT position FROM agentos.journal_heads WHERE workspace_id=%s",
            (workspace,)).fetchone()[0]
        with self.database.transaction(self.scope) as conn:
            current = epoch(conn, self.scope, project)
        self.admin.execute(
            "INSERT INTO agentos.launch_reservations(workspace_id,project_id,host_id,"
            "reservation_id,mission_id,workflow_version,owner,run_id,epoch,status,"
            "version,created_at,source_position)"
            " VALUES(%s,%s,%s,%s,%s,0,%s,%s,%s,'reserved',0,clock_timestamp(),%s)",
            (workspace, project, self.host, reservation, mission_id,
             f"{os.getpid()}:ghost", f"run-{reservation}", current, position))
        self.admin.execute(
            "INSERT INTO agentos.capacity_claims(workspace_id,project_id,reservation_id,"
            "mission_id,host_id,principal_id,engine_id,writable_paths,engine_cap,"
            "repository_cap,token,lease_until,epoch,status,version,created_at,source_position)"
            " VALUES(%s,%s,%s,%s,%s,%s,%s,'[]'::jsonb,1,1,gen_random_uuid(),"
            "clock_timestamp()+interval '1 hour',%s,'dispatched',0,clock_timestamp(),%s)",
            (workspace, project, reservation, mission_id, self.host,
             self.scope.principal, engine_id, current, position))

    def _release_ghost_claim(self, *, mission_id="ghost-mission"):
        self.admin.execute(
            "UPDATE agentos.capacity_claims SET status='released',token=NULL,"
            "lease_until=NULL,version=version+1"
            " WHERE workspace_id=%s AND mission_id=%s AND status<>'released'",
            (self.scope.workspace, mission_id))

    def _pool_health(self, host="first", engine="stub"):
        """The current registry's durable streak for one remote pool, else None."""
        _offerings, identity = self.service._load_remote_offerings()
        return remote_health.read(self.graph, host, engine, identity)

    @staticmethod
    def _host(name, engines=("stub",), *, slots=1):
        return {
            "name": name, "destination": f"{name}.local",
            "repository_path": f"/srv/{name}",
            "engines": list(engines),
            "engine_slots": {engine: slots for engine in engines},
            "os": "darwin", "architecture": "arm64",
            "version": "26.4", "capabilities": [],
        }

    def _write_hosts(self, *hosts):
        (self.state_root / "hosts.json").write_text(
            json.dumps({"hosts": list(hosts)}), encoding="utf-8")

    def _remote_run(self, host="first", engine="stub", *, started_at=None):
        offerings, identity = self.service._load_remote_offerings()
        selected = next(item for item in offerings if item.name == host)
        return self.graph.put_node("Run", {
            "engine": engine, "execution_host": host,
            "remote_host": selected.to_dict(),
            "remote_registry_identity": identity,
            "started_at": started_at or utc_now(),
        }, {"creator": "test"})

    def test_live_registry_removal_and_malformed_edit_are_fail_closed(self):
        self._write_hosts(self._host("first"))
        self.service.remote_transport.probe = mock.Mock(return_value={})
        selected = self.service._eligible_remote("stub", {"local": 1})
        self.assertEqual(selected.name, "first")

        # Removing the offering takes effect on the next score without a
        # MissionService reconstruction. The old tuple is not a capacity
        # cache, and malformed replacement bytes are local-only as well.
        self._write_hosts(self._host("first", ("other",)))
        self.assertIsNone(
            self.service._eligible_remote("stub", {"local": 1}))
        (self.state_root / "hosts.json").write_text(
            "{not-json", encoding="utf-8")
        self.assertIsNone(
            self.service._eligible_remote("stub", {"local": 1}))
        self.assertEqual(self.service.remote_transport.probe.call_count, 1)

        mission_id = self.approved()
        self._insert_ghost_claim()
        queued = self.service.start_run(mission_id=mission_id)
        self.assertEqual(queued["state"], "APPROVED")
        self.assertIn("at capacity", queued["blocked_reason"])

    def test_inflight_run_keeps_its_launch_host_after_registry_removal(self):
        self._write_hosts(self._host("first"))
        run = self._remote_run()
        self._write_hosts(self._host("second"))

        resolved = self.service._remote_host_for_run(run)

        self.assertEqual(resolved.name, "first")
        self.assertEqual(resolved.destination, "first.local")

    def test_retry_run_rescores_current_registry_without_failed_host_affinity(self):
        mission_id = self.approved()
        failed = mock.Mock()
        failed.allocate.side_effect = WorktreeError("git.worktree_add_failed")
        # A native launch runs on a service bound to its launch transaction,
        # so the worktree manager is replaced on the class.
        with mock.patch.object(MissionService, "_worktree_manager",
                               return_value=failed):
            self.assertEqual(self.service.dispatch_queued(), [])
        self.assertEqual(self.service.show(mission_id)["state"],
                         "RECOVERY_REQUIRED")

        # The failed placement is removed and a different pool is offered.
        self._write_hosts(self._host("second"))
        self.service.remote_transport.probe = mock.Mock(return_value={})
        # A native retry starts the run on a service bound to its retry
        # transaction, so start_run is replaced on the class.
        with mock.patch.object(
                MissionService, "start_run", autospec=True,
                side_effect=lambda service, mission_id: {
                    "mission_id": mission_id,
                    "host": service._eligible_remote(
                        "stub", {"local": 1}).name,
                }):
            retried = self.service.retry_run(mission_id)
        self.assertEqual(retried["host"], "second")

    def test_three_fast_provider_failures_park_only_the_affected_pool(self):
        self._write_hosts(self._host("first"), self._host("second"))
        self.service.remote_transport.probe = mock.Mock(return_value={})
        outcomes = {
            "status": "provider_failed", "provider_exit_code": 9,
            "reason": "token=supersecret provider refused",
        }
        self.service._record_remote_pool_outcome(
            self._remote_run(started_at="2020-01-01T00:00:00Z"), outcomes)
        slow = self._pool_health()
        self.assertIsNone(slow)
        for expected in (1, 2):
            self.service._record_remote_pool_outcome(
                self._remote_run(), outcomes)
            row = self._pool_health()
            self.assertEqual((row["failure_count"], row["parked"]),
                             (expected, 0))
            self.assertEqual(
                self.service._eligible_remote("stub", {"local": 1}).name,
                "first")

        self.service._record_remote_pool_outcome(self._remote_run(), outcomes)
        # Incidental JSON formatting is not a normalized registry change, so
        # it must not unpark the pool.
        (self.state_root / "hosts.json").write_text(json.dumps({"hosts": [
            self._host("first"), self._host("second"),
        ]}, indent=2), encoding="utf-8")
        selected = self.service._eligible_remote("stub", {"local": 1})
        self.assertEqual(selected.name, "second")

        health = diagnose(self.graph, mirror=self.no_mirror)["remote_pool_health"]
        self.assertEqual(health["parked_count"], 1)
        parked = health["parked_pools"][0]
        durable = self._pool_health()
        # Native: agentos/storage/remote_health.py status leaves failure_count
        # out of the remote_pool_health report, so the streak is read with
        # agentos.storage.remote_health.read.
        self.assertEqual(
            (parked["host"], parked["engine"], durable["failure_count"]),
            ("first", "stub", 3))
        self.assertIn("<redacted>", parked["reason"])
        self.assertNotIn("supersecret", parked["reason"])
        # Native: agentos/storage/remote_health.py status leaves
        # registry_identity out of the remote_pool_health report, so the
        # pool's identity is read with agentos.storage.remote_health.read.
        self.assertEqual(durable["registry_identity"],
                         self.service._load_remote_offerings()[1])
        shallow_health = diagnose(
            self.graph, deep=False)["remote_pool_health"]
        self.assertEqual(shallow_health, health)

    def test_success_resets_streak_and_registry_change_invalidates_park(self):
        self._write_hosts(self._host("first"))
        failed = {"status": "provider_failed", "reason": "provider refused"}
        for _ in range(2):
            self.service._record_remote_pool_outcome(
                self._remote_run(), failed)
        self.service._record_remote_pool_outcome(
            self._remote_run(), {"status": "succeeded"})
        self.service._record_remote_pool_outcome(self._remote_run(), failed)
        row = self._pool_health()
        self.assertEqual((row["failure_count"], row["parked"]), (1, 0))

        # Reach the threshold, then change normalized capacity. The same pool
        # becomes eligible under the new identity and begins with no streak.
        for _ in range(2):
            self.service._record_remote_pool_outcome(
                self._remote_run(), failed)
        self._write_hosts(self._host("first", slots=2))
        self.service.remote_transport.probe = mock.Mock(return_value={})
        selected = self.service._eligible_remote("stub", {"local": 1})
        self.assertEqual(selected.name, "first")
        # Native: agentos/storage/remote_health.py read returns no record for
        # a pool under a new registry identity, rather than a zeroed streak.
        self.assertIsNone(self._pool_health())

    def test_bare_approved_is_eligible(self):
        mission_id = self.approved()
        self.assertIsNone(self.service.show(mission_id)["blocked_reason"])
        self.assertEqual(self.service.dispatch_queued(), [mission_id])
        self.wait_for_run(mission_id)

    def test_startup_dispatches_immediately_after_reconcile(self):
        # RUNTIME-1 (#409) split serve() and the worker plane into separate
        # processes: reconcile/dispatch now belong to run_worker, not
        # serve() (serve() only starts the worker-plane supervisor — see
        # tests/test_cooccurrence.py::ServeStartupHookTest for that half).
        from agentos import worker as worker_mod

        order = []
        service = mock.Mock()
        service.state_root = Path(self.tmp.name) / "state"
        service.run_startup_canaries = mock.Mock(return_value={})
        service.reconcile.side_effect = lambda: order.append("reconcile")
        service.dispatch_queued.side_effect = lambda: order.append("dispatch")
        service.observe_orphaned_pipelines = mock.Mock()
        service.retire_stale_recovery_decisions = mock.Mock()

        stop_event = threading.Event()

        with mock.patch.object(worker_mod, "write_heartbeat"), \
                mock.patch("agentos.server.Driver") as driver:
            driver.return_value.start.side_effect = stop_event.set
            worker_mod.run_worker(
                service, stop_event=stop_event, parent_watch=False)

        self.assertEqual(order, ["reconcile", "dispatch"])

    def test_driver_tick_reconsiders_approved_and_preserves_polling(self):
        service = mock.Mock()
        service.list_missions.return_value = [
            {"mission_id": "running", "state": "RUNNING"},
            {"mission_id": "approved", "state": "APPROVED"},
        ]
        driver = Driver(service, interval=0)
        driver._stop_event.set = mock.Mock(side_effect=driver._stop_event.set)
        waits = 0
        def stop_after_tick(_):
            nonlocal waits
            waits += 1
            driver.stop()
        driver._stop_event.wait = stop_after_tick
        driver.run()
        service.poll.assert_called_once_with(mission_id="running")
        service.dispatch_queued.assert_called_once_with()

    def test_dispatch_failure_isolated_and_reported(self):
        first, second = self.approved(), self.approved()
        real = MissionService._worktree_manager
        calls = 0
        def manager(service, repository_root):
            nonlocal calls
            calls += 1
            if calls == 1:
                failed = mock.Mock()
                failed.allocate.side_effect = WorktreeError(
                    "git.worktree_add_failed")
                return failed
            return real(service, repository_root)
        # A native launch runs on a service bound to its launch transaction,
        # so the worktree manager is replaced on the class.
        with mock.patch.object(MissionService, "_worktree_manager",
                               autospec=True, side_effect=manager):
            self.assertEqual(self.service.dispatch_queued(), [second])
        self.assertEqual(self.service.show(first)["state"], "RECOVERY_REQUIRED")
        # Native: agentos/storage/service_launch.py start records
        # "launch failed: <error code>" as RECOVERY_REQUIRED's cause, as the
        # SQLite path does, and agentos/storage/service_observations.py
        # record_dispatch_failure preserves that transition's blocked_reason.
        self.assertIn("launch failed: git.worktree_add_failed",
                      self.service.show(first)["blocked_reason"])
        self.assertEqual(diagnose(self.graph, mirror=self.no_mirror)["dispatch_failures"], 1)
        self.wait_for_run(second)

    def test_dispatch_failure_with_no_run_offers_working_recovery_door(self):
        """A dispatch failure that terminalizes a mission before any run was
        created must never leave `recovery_hint` claiming no action is
        possible: retry_run re-attempts dispatch from the unchanged
        approval, and it actually works."""
        mission_id = self.approved()
        real = MissionService._worktree_manager
        calls = 0
        def manager(service, repository_root):
            nonlocal calls
            calls += 1
            if calls == 1:
                failed = mock.Mock()
                failed.allocate.side_effect = WorktreeError(
                    "git.worktree_add_failed")
                return failed
            return real(service, repository_root)
        # A native launch runs on a service bound to its launch transaction,
        # so the worktree manager is replaced on the class.
        with mock.patch.object(MissionService, "_worktree_manager",
                               autospec=True, side_effect=manager):
            self.assertEqual(self.service.dispatch_queued(), [])
        view = self.service.show(mission_id)
        self.assertEqual(view["state"], "RECOVERY_REQUIRED")
        self.assertIsNone(view["run_id"])
        hint = self.service.recovery_hint(mission_id)
        self.assertEqual(hint["recommended_action"], "retry_run")
        self.assertNotIn("no supported recovery action", hint["reason"])
        self.service.retry_run(mission_id)
        self.wait_for_run(mission_id)

    def test_claim_conflict_at_capacity_stays_approved_and_queued(self):
        """AR-9 cross-process races land as ordinary admission facts: a
        launch-claim conflict at engine capacity must never terminalize the
        mission into RECOVERY_REQUIRED. It stays APPROVED with the same
        `queued: ...` blocker shape `_admission_blocker` uses."""
        mission_id = self.approved()
        self._insert_ghost_claim()
        view = self.service.start_run(mission_id=mission_id)
        self.assertEqual(view["state"], "APPROVED")
        self.assertIn("at capacity", view["blocked_reason"] or "")
        with self.database.read_snapshot(self.scope) as conn:
            queued = conn.execute(
                "SELECT entered_at FROM agentos.queue_entries"
                " WHERE workspace_id=%s AND project_id=%s AND mission_id=%s",
                (self.scope.workspace, self.project, mission_id)).fetchone()
        self.assertIsNotNone(queued["entered_at"])
        self.assertEqual(diagnose(self.graph, mirror=self.no_mirror)["dispatch_failures"], 0)

    def test_claim_conflict_dispatches_automatically_once_capacity_frees(self):
        mission_id = self.approved()
        self._insert_ghost_claim()
        self.assertEqual(self.service.start_run(mission_id=mission_id)["state"],
                         "APPROVED")
        # No operator action taken; capacity frees on its own and the next
        # dispatch pass picks the still-APPROVED mission back up.
        self._release_ghost_claim()
        self.assertEqual(self.service.dispatch_queued(), [mission_id])
        self.wait_for_run(mission_id)

    def test_concurrent_dispatch_passes_loser_is_noop_not_failure(self):
        """Two dispatch passes racing the same mission resolve as one
        winner and one silent no-op: the loser must never be recorded as a
        dispatch failure or terminalize the mission."""
        mission_id = self.approved()
        barrier = threading.Barrier(2)
        def attempt():
            barrier.wait()
            self.service.dispatch_queued()
        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        runs = [node for _, node in self.graph.neighbors(
            mission_id, edge_type="executed_as", direction="out")]
        self.assertEqual(len(runs), 1)
        self.assertEqual(diagnose(self.graph, mirror=self.no_mirror)["dispatch_failures"], 0)
        self.assertNotEqual(
            self.service.show(mission_id)["state"], "RECOVERY_REQUIRED")
        self.wait_for_run(mission_id)

    def test_simultaneous_start_creates_one_run(self):
        mission_id = self.approved()
        barrier = threading.Barrier(3)
        outcomes = []
        def attempt():
            barrier.wait()
            try:
                outcomes.append(self.service.start_run(mission_id=mission_id))
            except ServiceError as exc:
                outcomes.append(exc.code)
        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()
        runs = [node for _, node in self.graph.neighbors(
            mission_id, edge_type="executed_as", direction="out")]
        self.assertEqual(len(runs), 1)
        self.assertIn("run.state_invalid", outcomes)
        self.wait_for_run(mission_id)

    def test_every_lease_freeing_transition_dispatches(self):
        holding = frozenset(MissionService._ACTIVE_STATES)
        for (prior, state), triggers in tr.TRANSITIONS.items():
            with self.subTest(prior=prior, state=state, triggers=triggers):
                expected = prior in holding and state not in holding
                self.assertEqual(
                    EFFECT_DISPATCH_QUEUED in effect_intents(prior, state),
                    expected,
                )


class WorkerObservabilityTest(NativeGraphCase):
    def setUp(self):
        super().setUp()

    def wait_until(self, predicate):
        from tests.support import wait_until
        wait_until(predicate, describe='worker observation')

    @staticmethod
    def read_json(path):
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    def test_worker_sigusr1_appends_all_threads_and_keeps_running(self):
        self._exercise_worker_dump(absolute=True)

    def test_relative_worker_root_creates_no_dump_file(self):
        self._exercise_worker_dump(absolute=False)

    def _exercise_worker_dump(self, *, absolute):
        state = self.root / 'state'
        log = state / 'logs' / 'thread-dumps.log'
        if absolute:
            log.parent.mkdir(parents=True)
            log.write_text('existing serve dump\n')
        script = textwrap.dedent('''
            import json, signal, sys, threading
            from pathlib import Path
            from unittest import mock
            from agentos import worker

            stop = threading.Event()
            signal.signal(signal.SIGTERM, lambda *_: stop.set())
            service = mock.Mock()
            service.state_root = Path(sys.argv[1])
            service.graph = None
            service.list_missions.return_value = []
            service.reconcile.return_value = []
            service.run_startup_canaries.side_effect = lambda: setattr(service, 'startup_canaries_ready', True)
            def first_sentinel():
                stop.wait()
            def second_sentinel():
                stop.wait()
            sentinels = [threading.Thread(target=fn) for fn in (first_sentinel, second_sentinel)]
            for thread in sentinels:
                thread.start()
            original = worker.write_heartbeat
            def publish(*args, **kwargs):
                result = original(*args, **kwargs)
                threads = threading.enumerate()
                if (kwargs.get('startup_complete') and not any(
                        thread.name in ('startup-heartbeat', 'pipeline-watchdog') for thread in threads)):
                    Path('threads.json').write_text(json.dumps([thread.ident for thread in threads]))
                return result
            with mock.patch.object(worker, 'write_heartbeat', side_effect=publish):
                worker.run_worker(service, heartbeat_interval=0.02, stop_event=stop)
            for thread in sentinels:
                thread.join()
        ''')
        env = dict(os.environ)
        env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
        process = subprocess.Popen(
            [sys.executable, '-c', script, str(state) if absolute else 'state'],
            cwd=self.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            manifest = self.root / 'threads.json'
            self.wait_until(lambda: self.read_json(manifest) or process.poll() is not None)
            self.assertIsNone(process.poll(), 'Worker exited before startup completed')
            beat = self.read_json(state / 'worker-heartbeat.json')
            self.assertTrue(beat['startup_complete'])
            self.assertIsInstance(beat['driver_last_tick_at'], float)
            self.assertEqual(beat['active_build_count'], 0)
            if absolute:
                identities = set(self.read_json(manifest))
                for dump_number in (1, 2):
                    process.send_signal(signal.SIGUSR1)
                    self.wait_until(lambda: log.read_text().count(' in first_sentinel') == dump_number)
                    dump = log.read_text()
                    self.assertTrue(dump.startswith('existing serve dump\n'))
                    dumped_threads = {int(value, 16) for value in re.findall(
                        r'(?:Current thread|Thread) 0x([0-9a-f]+)', dump)}
                    self.assertEqual(dumped_threads, identities)
                    self.assertEqual(dump.count(' in second_sentinel'), dump_number)
                    self.assertIsNone(process.poll())
                previous = self.read_json(state / 'worker-heartbeat.json')['at']
                self.wait_until(lambda: self.read_json(state / 'worker-heartbeat.json').get('at', 0) > previous)
            else:
                self.assertFalse(log.exists())
                self.assertFalse((self.root / 'logs').exists())
        finally:
            if process.poll() is None:
                process.terminate()
            stdout, stderr = process.communicate(timeout=15)
        self.assertEqual(process.returncode, 0, stdout + stderr)

    def test_driver_tick_advances_each_pass_and_stays_fixed_while_blocked(self):
        service = mock.Mock()
        entered, release = threading.Event(), threading.Event()
        # Each pass lists missions at a new time, then reaches its advance step.
        clock, pass_times, ticks = [5.0], [10.0, 20.0, 60.0], []

        def views(**_):
            clock[0] = pass_times[min(service.list_missions.call_count, 3) - 1]
            return []

        def flush():
            if service.notifier.flush_due_digests.call_count == 2:
                entered.set()
                if not release.wait(5):
                    raise AssertionError('Fixture did not release the blocked pass')

        service.list_missions.side_effect = views
        service.notifier.flush_due_digests.side_effect = flush
        with mock.patch('agentos.server.time.time', side_effect=lambda: clock[0]), \
                mock.patch('agentos.server.policy_api.fast_path_enabled', return_value=False), \
                mock.patch('agentos.policy.get_int', return_value=1):
            driver = Driver(service, interval=0)
            self.assertIsNone(Driver.last_tick_at)
            self.assertIsNone(driver.driver_tick_at())
            driver.record_driver_thread_start()
            # Before any pass, the Driver reports when its thread started.
            self.assertIsNone(driver.last_tick_at)
            self.assertEqual(driver.driver_tick_at(), 5.0)

            def between_passes(_):
                ticks.append(driver.driver_tick_at())
                if len(ticks) == 3:
                    driver.stop()

            driver._stop_event.wait = between_passes
            driver.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(ticks, [10.0])
                # The second pass ticked when its advance step began, then
                # blocked; the tick stays put however long it is stuck.
                clock[0] = 40.0
                self.assertEqual(driver.driver_tick_at(), 20.0)
                self.assertEqual(driver.last_tick_at, 20.0)
                release.set()
                driver.join(timeout=5)
                self.assertFalse(driver.is_alive())
                self.assertEqual(ticks, [10.0, 20.0, 60.0])
            finally:
                release.set()
                driver.stop()
                driver.join(timeout=5)

    def test_driver_tick_is_recorded_by_the_advance_step(self):
        service = mock.Mock()
        driver = Driver(service, interval=0)
        with mock.patch('agentos.server.time.time', return_value=123.0), \
                mock.patch('agentos.policy.get_int', return_value=1):
            self.assertEqual(driver._advance_concurrently([]), [])
        self.assertEqual(driver.last_tick_at, 123.0)
        self.assertEqual(driver.driver_tick_at(), 123.0)

    def test_worker_publishes_tick_and_all_active_build_states_after_startup(self):
        from agentos import worker
        active = ('APPROVED', 'RUNNING', 'VERIFYING', 'REVIEWING', 'DRAFT_READY')
        rows = [{'mission_id': str(index), 'state': state} for index, state in enumerate(
            (*active, 'FAILED', 'COMPLETED', 'RECOVERY_REQUIRED'))]
        service = mock.Mock()
        service.state_root = self.root
        service.graph = None
        service.list_missions.side_effect = lambda *, states: [row for row in rows if row['state'] in states]
        service.reconcile.return_value = []
        service.run_startup_canaries.side_effect = lambda: setattr(service, 'startup_canaries_ready', True)
        stop, beats = threading.Event(), []
        calls = []
        driver = SimpleNamespace(
            tick=None, record_driver_thread_start=lambda: calls.append('record_start'),
            driver_tick_at=lambda: driver.tick if driver.tick is not None else 100.0,
            start=lambda: calls.append('start'), stop=lambda: None, join=lambda: None)
        original = worker.write_heartbeat

        def publish(*args, **kwargs):
            beat = original(*args, **kwargs)
            if beat.get('startup_complete'):
                beats.append(beat)
                if len(beats) == 1:
                    rows.append({'mission_id': 'extra', 'state': 'RUNNING'})
                    driver.tick = 200.0
                else:
                    stop.set()
            return beat

        with mock.patch('agentos.server.Driver', return_value=driver), \
                mock.patch.object(worker, 'write_heartbeat', side_effect=publish):
            worker.run_worker(service, heartbeat_interval=0.01, stop_event=stop, parent_watch=False)
        self.assertEqual([(beat['driver_last_tick_at'], beat['active_build_count']) for beat in beats],
                         [(100.0, 5), (200.0, 6)])
        self.assertEqual(beats[-1]['verifying_reviewing'], ['2', '3'])
        self.assertEqual(calls, ['record_start', 'start'])

    def test_native_active_count_and_pipeline_use_the_same_scoped_read_path(self):
        from agentos.storage import worker_projects
        from agentos.storage.project_graph import ProjectGraph
        service = mock.Mock(spec=MissionService)
        service.graph = mock.Mock(spec=ProjectGraph)
        service.graph.database = mock.MagicMock()
        service.graph.scope = SimpleNamespace(workspace=uuid4())
        service.graph.project = uuid4()
        active = ('APPROVED', 'RUNNING', 'VERIFYING', 'REVIEWING', 'DRAFT_READY')
        rows = [{'mission_id': str(index), 'state': state} for index, state in enumerate(active)]
        # Parked verification still counts as an active Build, even though it
        # is intentionally omitted from verifying_reviewing's live pipelines.
        rows[2]['blocked_reason'] = 'pipeline recovery choice requested'
        service.list_missions.side_effect = AssertionError('Native heartbeat must not hydrate missions')
        with mock.patch('agentos.storage.mission_rows.PostgresMissionRows') as reader, \
                mock.patch.object(worker_projects, 'pipeline_evidence', return_value=[
                    {'mission_id': '2', 'recovery_pending': True}]):
            reader.return_value.all_current.side_effect = lambda *, states: [row for row in rows if row['state'] in states]
            self.assertEqual(worker_projects.active_build_count(service), 5)
            self.assertEqual(worker_projects.pipeline_rows(service), [rows[3]])
            reader.assert_has_calls([
                mock.call(service.graph.database, service.graph.scope, service.graph.project),
                mock.call().all_current(states=active),
                mock.call(service.graph.database, service.graph.scope, service.graph.project),
                mock.call().all_current(states=('VERIFYING', 'REVIEWING'))])
        service.list_missions.assert_not_called()

    def test_multi_project_heartbeat_uses_oldest_tick_and_sums_counts(self):
        from agentos import worker
        from agentos.storage import worker_projects
        from agentos.storage.project_graph import ProjectGraph
        first, second = uuid4(), uuid4()
        services = []
        for project in (first, second):
            bound = mock.Mock()
            bound.state_root = self.root
            bound.graph = mock.Mock(spec=ProjectGraph)
            bound.graph.project = project
            bound.graph.runtime_config = {'worker_projects': [str(first), str(second)]}
            bound.graph.scope = object()
            services.append(bound)
        stop, barrier = threading.Event(), threading.Barrier(2)
        beats = []
        original = worker.write_heartbeat

        def publish(*args, **kwargs):
            result = original(*args, **kwargs)
            beats.append(result)
            return result

        def project_worker(bound, *, heartbeat, **_):
            project = bound.graph.project
            heartbeat(canaries_ready=True, startup_complete=True,
                      driver_last_tick_at=100.0 if project == first else 200.0,
                      active_build_count=2 if project == first else 3)
            barrier.wait(timeout=5)
            if project == first:
                heartbeat(canaries_ready=True, startup_complete=True,
                          driver_last_tick_at=300.0, active_build_count=4)
                stop.set()

        with mock.patch.object(worker_projects, 'validate'), \
                mock.patch('agentos.storage.http_service.compose', return_value=(services[1], mock.Mock())), \
                mock.patch('agentos.storage.service_launch.close_bound_service'), \
                mock.patch.object(worker, 'write_heartbeat', side_effect=publish):
            worker_projects.run_projects(services[0], project_worker, stop_event=stop)
        completed = [beat for beat in beats if beat.get('startup_complete')]
        self.assertEqual([(beat['driver_last_tick_at'], beat['active_build_count']) for beat in completed],
                         [(100.0, 5), (200.0, 7)])
        self.assertEqual(completed[-1]['projects'], [str(first), str(second)])
        self.assertIsNone(beats[1]['driver_last_tick_at'])

    def test_infra_status_reports_driver_age_and_count_or_null_without_tick(self):
        from agentos.server import _get_infra_status
        from agentos.worker import write_heartbeat
        request, service = mock.Mock(), SimpleNamespace(state_root=self.root)
        with mock.patch('agentos.server.time.time', return_value=1000.0):
            for fields, expected in (
                    ({'driver_last_tick_at': 975.0, 'active_build_count': 5}, (25, 5)),
                    ({'driver_last_tick_at': 999.0, 'active_build_count': 0}, (1, 0)),
                    ({'active_build_count': 8}, (None, None))):
                with self.subTest(fields=fields):
                    write_heartbeat(self.root, canaries_ready=True, **fields)
                    _get_infra_status(request, service, None, None)
                    status = request._send_json.call_args.args[0]['worker']
                    self.assertEqual((status['driver_tick_age_seconds'], status['active_build_count']), expected)
            # A heartbeat from before these fields existed, and no heartbeat,
            # both remain readable during upgrade and process loss.
            for legacy in ({'at': 990.0, 'pid': 123}, None):
                target = self.root / 'worker-heartbeat.json'
                if legacy is None:
                    target.unlink()
                else:
                    target.write_text(json.dumps(legacy))
                _get_infra_status(request, service, None, None)
                status = request._send_json.call_args.args[0]['worker']
                self.assertIsNone(status['driver_tick_age_seconds'])
                self.assertIsNone(status['active_build_count'])


if __name__ == "__main__":
    unittest.main()
