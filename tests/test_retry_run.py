"""retry_run: re-execute a still-approved mission after an empty/infra-failed
run, under the same digest, with a fresh worktree. Also covers stdin_mode."""

from contextlib import ExitStack
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentos.ids import utc_now
from agentos.runner import fly_exec
from agentos.runner.fly_exec import FlyExecTransport
from agentos.runner.process import launch
from agentos.runner.remote import RemoteHost
from agentos.runner.worktrees import WorktreeAllocation
from agentos.service import MissionService
from agentos.storage import startup_reconcile
from agentos.storage.database import StorageError
from agentos.storage.pipeline_restart import prior_claims
from agentos.storage.process_registry import PostgresProcessRegistry
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_launch import observe_remote_supervisor

from tests.factories import NativeGraphCase
from tests.native_case import NativeCase, refuse_sqlite_graph
from tests.test_fly_exec import NOW, TOKEN, StubMachines, fly_entry, machine, stub_containment
from tests.test_service_loop import (
    APPROVE_REVIEW, GOOD_SCRIPT, StubEngine, StubOracle, ledgered, proposal,
)
from tests.support import (
    copy_repository_fixture, git, use_fly_verification_boundary, wait_until)
from tests.support_scorer import FakeGradeScorer
from tools.postgres_rehearsal import mission_services
from tools.postgres_run_retry_proof import approved, failed
from tools.postgres_startup_checks import IDENTITY


class FlagScript(StubEngine):
    """Does nothing until the flag file exists; then does the real work."""

    def __init__(self, flag: Path):
        super().__init__(
            f"if [ -f {flag} ]; then {GOOD_SCRIPT}; "
            f"else {ledgered('true')}; fi"
        )


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class RetryRunTest(NativeGraphCase):
    def setUp(self):
        from agentos.engine_health import record_planning_schema_event

        super().setUp()
        use_fly_verification_boundary(self)
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link, so an
        # unresolved checkout binding never matches it.
        root = self.root.resolve()
        self.repo = root / "repo"
        copy_repository_fixture(self.repo)
        self.state_root = self.root / "state"
        self.state_root.mkdir()
        self.flag = root / "go-flag"
        # The native planner requires a passing planning-schema check and a
        # checkout bound to this project on the service's host.
        record_planning_schema_event(self.graph, "stub", passed=True)

    def _wait(self, service, mission_id, states):
        last = {}

        def reached():
            last["view"] = service.poll(mission_id=mission_id)
            return last["view"] if last["view"]["state"] in states else None

        return wait_until(
            reached,
            describe=lambda: (
                f"never reached {states}; last: "
                f"{last.get('view', {}).get('state')} "
                f"({last.get('view', {}).get('blocked_reason')})"),
            evidence=lambda: last.get("view"))

    def test_empty_run_then_retry_run_succeeds(self):
        service = self.make_service(
            oracle_transports={"stub": StubOracle("stub", [proposal()]),
                               "reviewer": StubOracle("reviewer", [APPROVE_REVIEW])},
            engines={"stub": FlagScript(self.flag)},
        )
        self.identities.bind_checkout(
            self.scope.workspace, service.registry.host, self.repo.as_posix(), self.project)
        # ScorerUnavailable under a bare test state root (fail-closed by
        # design); the shared fake keeps the run on the real scored gate path.
        service.review_scorer = FakeGradeScorer()
        view = service.new_idea(idea_text="x", repo_root=self.repo.as_posix(),
                                engine="stub")
        mission_id = view["mission_id"]
        service.approve(mission_id=mission_id, digest=view["mission_digest"],
                        base_commit=view["mission"]["repository"]["base_commit"])
        service.start_run(mission_id=mission_id)
        failed = self._wait(service, mission_id, {"FAILED"})
        self.assertIn("already-satisfied claim rejected", failed["blocked_reason"])
        self.assertIn("src/out.txt: No such file", failed["blocked_reason"])

        self.flag.write_text("go\n")   # "the infra issue is fixed"
        service.retry_run(mission_id)
        final = self._wait(service, mission_id, {"WAITING", "FAILED", "DRAFT_READY"})
        self.assertEqual(final["state"], "WAITING")
        evidence = final["evidence"]
        if evidence["skipped"].get("verification") is True:
            self.assertIsNone(evidence["passed"])
        else:
            self.assertTrue(evidence["passed"])

    def test_stdin_mode_devnull_keeps_prompt_off_stdin(self):
        run_dir = Path(self.tmp.name) / "sdrun"
        handle = launch(
            run_node_id="sd1", run_dir=run_dir,
            argv=["/bin/sh", "-c", "cat; echo END"], cwd=Path(self.tmp.name),
            prompt="SECRET_PROMPT", timeout_seconds=30, stdin_mode="devnull",
        )
        outcome = wait_until(
            handle.outcome,
            describe=lambda: "supervisor never recorded an outcome",
            evidence=lambda: {
                "exit_code": handle.exit_code(),
                "supervisor_alive": handle.supervisor_alive(),
            })
        self.assertEqual(outcome["status"], "succeeded")
        stdout = handle.paths.stdout.read_text()
        self.assertNotIn("SECRET_PROMPT", stdout)
        self.assertIn("END", stdout)


def approved_payload(case, service, root):
    """A planned Mission payload for engine ``stub`` whose checkout is bound to ``case.core``."""
    from agentos.engine_health import record_planning_schema_event
    from tests.factories import ScriptedOracleTransport
    from tests.test_planning_interview import proposal
    repository = root / "approval-repo"
    repository.mkdir()
    (repository / "app.py").write_text("def admin_help():\n    return 'Admin help'\n")
    git(repository, "init", "-q", "-b", "main")
    git(repository, "add", "-A")
    git(repository, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "seed")
    parsed = proposal()
    parsed["mission"]["writable_paths"] = ["app.py"]
    graph = service.graph
    public = MissionService(
        graph, state_root=root, oracle_transports={"stub": ScriptedOracleTransport([parsed])},
        engines={"stub": object()},
        persistence=PostgresServicePersistence(graph, host=case.core, notification_channels=[]))
    case.addCleanup(public.notifier.close)
    record_planning_schema_event(graph, "stub", passed=True)
    view = public.new_idea(idea_text="Add offline admin help", repo_root=str(repository), engine="stub")
    payload = dict(graph.require(view["mission_id"]).payload)
    case.identities.bind_checkout(case.scope.workspace, case.core, payload["repository"]["root"], case.project)
    return payload


class PlacedRunRetryNativeTest(NativeCase):
    """retry_run on the native store for a Run whose supervisor ran on a Fly
    host, and for the local candidate adopted from one. Until this test the
    native retry bound only a local supervisor and refused both with
    storage.startup_placement_reconciliation_required."""

    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory(prefix="aos-fly-retry-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.core = self.identities.host(self.scope.workspace, "core")
        self.fly = self.identities.host(self.scope.workspace, "fly-claude")
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.service, _ = stack.enter_context(mission_services(
            self.database, self.scope, self.reader, self.project, self.core, self.root))
        self.payload = approved_payload(self, self.service, self.root)
        self.worker = RemoteHost.from_dict(fly_entry(self.root / "worker-repo"))
        self.app = StubMachines(self.root / "machine", [machine("stopped")])
        self.app.advance = lambda seconds: None
        self.service.remote_transport = FlyExecTransport(
            state_root=self.root / "fly-state", token=TOKEN, http=self.app.http,
            policy=lambda key: {fly_exec.ENABLED_KEY: True, fly_exec.MINUTES_KEY: 120}[key],
            containment=stub_containment, repository_access=lambda: None,
            clock=lambda: NOW, monotonic=lambda: 0.0, sleep=lambda seconds: None,
            poll_seconds=0.1, state_polls=3, private_address="")

    def _placed(self, label, *, status="lost", recovery=True, registered=True,
                blocked="lost failed on fly-claude: remote.supervisor_lost"):
        """A mission whose Run executed on the Fly host; RECOVERY_REQUIRED when ``recovery``."""
        approved(self.service, self.payload, label)
        run_id = "run-" + label
        remote_state = f"{self.worker.repository_path}/.agentos-remote"
        allocation = WorktreeAllocation(
            run_id=run_id, repository_root=self.worker.repository_path,
            base_commit=self.payload["repository"]["base_commit"], branch_name="agentos/" + label,
            worktree_path=f"{remote_state}/worktrees/{run_id}", created_at=utc_now())
        remote_run_dir = f"{remote_state}/runs/{run_id}"
        graph = self.service.graph
        run = graph.put_node("Run", {
            "engine": self.payload["engine"], "execution_host": self.worker.name,
            "remote_host": self.worker.to_dict(), "allocation": allocation.to_dict(),
            "run_dir": str(self.root / "runs" / run_id),
            "remote_location": {"supervisor_pid": 4242, "run_dir": remote_run_dir, "machine_id": "m1machine"},
            "remote_run_dir": remote_run_dir, "placement": {"host_id": str(self.fly)},
            "started_at": utc_now(), "prompt": "fixture",
        }, {"creator": "agentos", "mission": label}, node_id=run_id)
        graph.put_edge(label, run.id, "executed_as")
        if registered:
            observe_remote_supervisor(self.service.registry, graph, run, {"host_id": str(self.fly)})
        self.service._observe(label, "RUNNING", trigger="launch",
                              cursor=self.service._cursor(label), run_id=run_id)
        if registered and status != "running":
            self.service.registry.mark(run_id, status)
        if recovery:
            self.service._observe(label, "RECOVERY_REQUIRED", trigger="supervisor_lost",
                                  cursor=self.service._cursor(label), run_id=run_id,
                                  blocked=blocked)
        return run

    def _adopted(self, label, remote_run):
        """The local candidate adopted from ``remote_run``, whose return then failed."""
        manager = self.service._worktree_manager(self.payload["repository"]["root"])
        allocation = manager.ensure_allocation(
            run_id=f"prepared-{remote_run.id}", base_commit=self.payload["repository"]["base_commit"],
            branch_name=f"agentos/prepared-{remote_run.id}")
        graph = self.service.graph
        run = graph.put_node("Run", {
            "engine": self.payload["engine"], "execution_host": "local",
            "run_kind": "prepared_candidate", "allocation": allocation.to_dict(),
            "run_dir": str(self.root / "runs" / remote_run.id / "engine"),
            "started_at": utc_now(), "prompt": "fixture",
            "prepared_candidate": {
                "remote_run_id": remote_run.id, "remote_host": self.worker.name,
                "remote_repository": self.worker.repository_path,
                "base_commit": self.payload["repository"]["base_commit"],
                "branch": "agentos/" + label, "head_commit": "f" * 40},
        }, {"creator": "agentos", "mission": label}, node_id=f"local-{label}")
        graph.put_edge(label, run.id, "executed_as")
        graph.put_edge(run.id, remote_run.id, "derived_from")
        self.service._observe(label, "RUNNING", trigger="reconcile",
                              cursor=self.service._cursor(label), run_id=run.id)
        self.service._observe(label, "RECOVERY_REQUIRED", trigger="supervisor_lost",
                              cursor=self.service._cursor(label), run_id=run.id,
                              blocked="remote candidate return failed: fly_exec.machine_missing")
        return run

    def _retry(self, label):
        with mock.patch.object(MissionService, "start_run", return_value={"state": "APPROVED"}) as start, \
                mock.patch.object(startup_reconcile, "load_recorded_identity",
                                  side_effect=AssertionError("no local supervisor file is read")):
            view = self.service.retry_run(label)
        self.assertEqual(start.call_count, 1)
        self.assertEqual(view["state"], "APPROVED")
        self.assertEqual(self.service._mission_row(label)["state"], "APPROVED")

    def _registry_status(self, run_id):
        with self.service.graph.transaction() as tx:
            return tx.conn.execute(
                "SELECT status FROM process_registry WHERE workspace_id=%s AND run_node_id=%s",
                (self.scope.workspace, run_id)).fetchone()["status"]

    def test_lost_fly_run_is_reapproved_like_a_local_one(self):
        run = self._placed("fly-lost")
        self._retry("fly-lost")
        self.assertTrue(self.service.graph.produced_events(run.id, kind="recovery.rerun"))
        with self.service.graph.transaction() as tx:
            claims = prior_claims(tx, run.id)
        self.assertEqual(len(claims), 1)
        self.assertTrue(claims[0].payload["retained_worktree"])

    def test_a_running_registry_row_is_reobserved_on_the_fly_host_first(self):
        run = self._placed("fly-running", status="running")
        # A started Machine answers `running` for a live supervisor: refused,
        # exactly like a local supervisor that is still alive.
        with mock.patch.object(self.service.remote_transport, "poll", return_value={"status": "running"}):
            with self.assertRaises(StorageError) as refused:
                self.service.retry_run("fly-running")
        self.assertEqual(str(refused.exception), "storage.run_retry_process_outcome_unresolved")
        self.assertEqual(self._registry_status(run.id), "running")
        # The real Fly lane on a stopped Machine (its root filesystem gone)
        # reports the run lost without starting anything; the row is marked.
        self._retry("fly-running")
        self.assertEqual(self._registry_status(run.id), "lost")
        self.assertFalse(any(call.get("method") == "POST" and call.get("path", "").endswith("/start")
                             for call in self.app.calls), self.app.calls)

    def test_adopted_candidate_run_is_reapproved_from_its_remote_origin(self):
        remote_run = self._placed("fly-adopted", status="finished", recovery=False)
        local = self._adopted("fly-adopted", remote_run)
        self._retry("fly-adopted")
        self.assertTrue(self.service.graph.produced_events(local.id, kind="recovery.rerun"))

    def test_an_interrupted_fly_hosted_verification_is_resumable(self):
        # Hot-restart plan step 3: the pipeline recovery paths required a local
        # supervisor, so every Fly-hosted verification interruption became an
        # owner card whose own "resume" answer failed as well.
        from agentos.workflow import ObservedEvent
        run = self._placed("fly-verifying", status="finished", recovery=False)
        with self.service.graph.transaction() as tx:
            tx.apply_workflow(ObservedEvent(mission_id="fly-verifying", to_state="VERIFYING", trigger="verify_begin",
                expected_version=self.service._cursor("fly-verifying").version, run_id=run.id))
        row = self.service._mission_row("fly-verifying")
        with self.assertRaises(StorageError) as local_only:
            startup_reconcile.verified_handle(self.service, row)
        self.assertEqual(str(local_only.exception), "storage.startup_placement_reconciliation_required")
        startup_reconcile.pipeline_owner(self.service, row)  # validated by its registry row on the Fly host
        self._placed("fly-verifying-unregistered", status="finished", recovery=False, registered=False)
        with self.assertRaises(StorageError) as refused:
            startup_reconcile.pipeline_owner(self.service, self.service._mission_row("fly-verifying-unregistered"))
        self.assertEqual(str(refused.exception), "storage.startup_process_unavailable")

    def test_a_placed_run_without_a_registry_row_is_still_refused(self):
        self._placed("fly-unregistered", registered=False)
        with self.assertRaises(StorageError) as refused:
            self.service.retry_run("fly-unregistered")
        self.assertEqual(str(refused.exception), "storage.startup_process_unavailable")

    def _collected(self, label, run):
        """The run's candidate, collected into the core's repository at poll
        time (refs/agentos/incoming/<run>) with the outcome the poll read."""
        from agentos.remote_poll import COLLECTED_KIND
        repository = Path(self.payload["repository"]["root"])
        base = self.payload["repository"]["base_commit"]
        scratch = self.root / f"scratch-{label}"
        git(self.root, "clone", "-q", str(repository), str(scratch))
        git(scratch, "checkout", "-q", base)
        (scratch / "app.py").write_text("def admin_help():\n    return 'Offline admin help'\n")
        git(scratch, "add", "-A")
        git(scratch, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", "candidate")
        head = git(scratch, "rev-parse", "HEAD")
        reference = f"refs/agentos/incoming/{run.id}"
        git(repository, "fetch", "-q", str(scratch), f"HEAD:{reference}")
        handoff = {"base_commit": base, "branch": "agentos/" + label, "head_commit": head}
        self.service._event(run.id, COLLECTED_KIND, {**handoff, "reference": reference})
        run_dir = Path(run.payload["run_dir"])
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "outcome").write_text(json.dumps({
            "status": "succeeded", "provider_exit_code": 0, "run_id": run.id, "handoff": handoff}))
        return head

    def test_retry_pipeline_readopts_the_collected_candidate_without_a_machine(self):
        remote_run = self._placed("fly-collected", status="finished",
                                  blocked="sync_artifacts failed on fly-claude after run.succeeded: "
                                          "remote.artifact_sync_failed")
        head = self._collected("fly-collected", remote_run)
        finalized = []
        with mock.patch.object(MissionService, "_finalize_succeeded_run",
                               side_effect=lambda *args, **kwargs: finalized.append(args)), \
                mock.patch.object(MissionService, "_origin_branch_head", return_value=None), \
                mock.patch.object(MissionService, "start_run",
                                  side_effect=AssertionError("the engine must not run again")):
            view = self.service.retry_pipeline("fly-collected")
        self.assertEqual(view["state"], "RUNNING", view.get("blocked_reason"))
        [(mission_id, local, allocation, _manager)] = [args[:4] for args in finalized]
        self.assertEqual(mission_id, "fly-collected")
        self.assertEqual(local.payload["prepared_candidate"]["head_commit"], head)
        self.assertEqual(local.payload["prepared_candidate"]["remote_run_id"], remote_run.id)
        self.assertEqual(git(Path(allocation.worktree_path), "rev-parse", "HEAD"), head)
        self.assertEqual(self.service._mission_row("fly-collected")["run_id"], local.id)
        # The stopped Machine stays stopped: the worker's artifacts were
        # optional, and the collected copy carried the candidate.
        self.assertFalse(any(call.get("method") == "POST" and call.get("path", "").endswith("/start")
                             for call in self.app.calls), self.app.calls)
        self.assertEqual(len(self.service.graph.produced_events(remote_run.id, kind="artifacts.sync_skipped")), 1)
        with self.service.graph.transaction() as tx:
            claims = prior_claims(tx, remote_run.id)
        self.assertEqual([claim.payload["action"] for claim in claims], ["retry_pipeline"])

    def test_retry_pipeline_without_a_collected_candidate_keeps_todays_refusal(self):
        from agentos.errors import ServiceError
        self._placed("fly-uncollected", status="finished")
        with self.assertRaises(ServiceError) as refused:
            self.service.retry_pipeline("fly-uncollected")
        self.assertEqual(refused.exception.code, "recovery.action_ineligible")
        self.assertEqual(self.service._mission_row("fly-uncollected")["state"], "RECOVERY_REQUIRED")


class LaunchRetryNativeCase(NativeCase):
    """A native service whose dispatches start a real stub supervisor."""

    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory(prefix="aos-orphan-retry-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.core = self.identities.host(self.scope.workspace, "core")
        stack = ExitStack()
        self.addCleanup(stack.close)
        queued, _ = stack.enter_context(mission_services(
            self.database, self.scope, self.reader, self.project, self.core, self.root))
        self.payload = approved_payload(self, queued, self.root)
        self.service = MissionService(
            queued.graph, state_root=self.root, engines={"stub": StubEngine(ledgered("exit 7"))},
            oracle_transports={},
            persistence=PostgresServicePersistence(queued.graph, host=self.core, notification_channels=[]))
        self.addCleanup(self.service.notifier.close)
        self.executor = self.service.executor

    def _reservation(self, mission_id):
        with self.service.graph.transaction() as tx:
            return tx.conn.execute(
                "SELECT r.*,c.status AS claim_status,c.version AS claim_version FROM launch_reservations r "
                "JOIN capacity_claims c ON c.workspace_id=r.workspace_id AND c.reservation_id=r.reservation_id "
                "WHERE r.workspace_id=%s AND r.project_id=%s AND r.mission_id=%s "
                "ORDER BY r.workflow_version DESC LIMIT 1",
                (tx.scope.workspace, tx.project, mission_id)).fetchone()

    def _settlements(self, mission_id):
        return [node for _, node in self.service.graph.neighbors(mission_id, edge_type="receipt_of", direction="in")
                if node.type == "Receipt" and node.payload.get("effect") == "launch_orphan_settled"]

    def _released(self, reservation_id):
        with self.service.graph.transaction() as tx:
            return tx.conn.execute(
                "SELECT r.status,c.status AS claim_status FROM launch_reservations r JOIN capacity_claims c "
                "ON c.workspace_id=r.workspace_id AND c.reservation_id=r.reservation_id "
                "WHERE r.workspace_id=%s AND r.reservation_id=%s",
                (tx.scope.workspace, reservation_id)).fetchone()

    def _exited(self, label, saved):
        """Wait until the supervisor the dispatch cancelled has exited."""
        run_dir = self.root / "runs" / saved["run_id"]
        wait_until(lambda: not self.executor.matching_supervisors(
            run_dir=run_dir, mission_id=label, reservation_id=saved["reservation_id"], run_node_id=saved["run_id"]),
            describe=lambda: "the cancelled supervisor never exited")

    def _orphaned(self, label, dispatch=None):
        """Dispatch ``label`` (approved here unless ``dispatch`` is given) and
        cancel the registry write after its Run is recorded."""
        from psycopg.errors import QueryCanceled
        if dispatch is None:
            approved(self.service, self.payload, label)
            dispatch = lambda: self.service.start_run(mission_id=label)  # noqa: E731
        graph, seen = self.service.graph, []
        prior = self.service._mission_row(label)["run_id"]
        earlier = {node.id for _, node in graph.neighbors(label, edge_type="executed_as", direction="out")}

        def canceled(registry, handle):
            run = graph.get(handle.run_node_id)
            bound = [node.id for _, node in graph.neighbors(label, edge_type="executed_as", direction="out")
                     if node.id not in earlier]
            seen.append((handle, run, bound))
            raise QueryCanceled("canceling statement due to statement timeout")

        with mock.patch.object(PostgresProcessRegistry, "record", autospec=True, side_effect=canceled), \
                mock.patch.object(self.executor, "launch", wraps=self.executor.launch) as launch:
            with self.assertRaises(QueryCanceled):
                dispatch()
        self.assertEqual(launch.call_count, 1)
        [(handle, run, bound)] = seen
        self.assertEqual(run.type, "Run")
        self.assertEqual(bound, [run.id])
        row = self.service._mission_row(label)
        self.assertEqual((row["state"], row["run_id"]), ("RECOVERY_REQUIRED", prior))
        saved = self._reservation(label)
        self.assertEqual((saved["status"], saved["claim_status"], saved["run_id"]),
                         ("reserved", "reconciliation_required", run.id))
        self.assertEqual(Path(run.payload["run_dir"]).resolve(), (self.root / "runs" / run.id).resolve())
        self._exited(label, saved)
        return row, saved, handle

    def _assert_unsettled(self, label, row, saved):
        self.assertEqual(self._settlements(label), [])
        self.assertEqual(self.service._mission_row(label), row)
        current = self._reservation(label)
        for key in ("reservation_id", "status", "version", "claim_status", "claim_version"):
            self.assertEqual(current[key], saved[key], key)


class OrphanLaunchRetryNativeTest(LaunchRetryNativeCase):
    """retry_run after a native dispatch whose process row write failed once
    the executor had started and the Run node and executed_as edge were
    written. The Mission is RECOVERY_REQUIRED naming no Run, and its
    reservation and claim stay held for reconciliation."""

    def test_orphan_launch_is_settled_and_dispatched_once(self):
        row, saved, _ = self._orphaned("orphan-retry")
        with mock.patch.object(self.executor, "launch", wraps=self.executor.launch) as launch:
            view = self.service.retry_run("orphan-retry")
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(view["state"], "RUNNING", view.get("blocked_reason"))
        current = self.service._mission_row("orphan-retry")
        self.assertEqual(current["state"], "RUNNING")
        self.assertIsNotNone(current["run_id"])
        self.assertNotEqual(current["run_id"], saved["run_id"])
        [receipt] = self._settlements("orphan-retry")
        self.assertEqual(
            {key: receipt.payload[key] for key in ("mission", "run", "reservation_id", "executor_entered")},
            {"mission": "orphan-retry", "run": saved["run_id"], "reservation_id": saved["reservation_id"],
             "executor_entered": True})
        old = self._released(saved["reservation_id"])
        with self.service.graph.transaction() as tx:
            aborted = tx.conn.execute(
                "SELECT 1 FROM journal WHERE workspace_id=%s AND project_id=%s AND kind='launch.aborted' "
                "AND convert_from(body,'UTF8')::jsonb#>>'{payload,reservation_id}'=%s",
                (tx.scope.workspace, tx.project, saved["reservation_id"])).fetchone()
            claims = prior_claims(tx, None, mission_id="orphan-retry")
        self.assertEqual((old["status"], old["claim_status"]), ("aborted", "released"))
        self.assertIsNotNone(aborted)
        self.assertEqual(len(claims), 1)
        self.assertEqual(row["workflow_version"] - 1, receipt.payload["workflow_version"])
        outcome = self.service.registry.get(current["run_id"]).wait(timeout_seconds=15)
        self.assertEqual(outcome["status"], "provider_failed")

    def test_an_orphaned_retry_dispatch_settles_its_retry_claim(self):
        from agentos.runner.worktrees import WorktreeManager
        approved(self.service, self.payload, "orphan-of-retry")
        with mock.patch.object(WorktreeManager, "allocate", side_effect=RuntimeError("fixture allocation failure")):
            with self.assertRaises(RuntimeError):
                self.service.start_run(mission_id="orphan-of-retry")
        self.assertEqual(self.service._mission_row("orphan-of-retry")["run_id"], None)
        self._orphaned("orphan-of-retry", dispatch=lambda: self.service.retry_run("orphan-of-retry"))
        view = self.service.retry_run("orphan-of-retry")
        self.assertEqual(view["state"], "RUNNING", view.get("blocked_reason"))
        [receipt] = self._settlements("orphan-of-retry")
        with self.service.graph.transaction() as tx:
            first, second = prior_claims(tx, None, mission_id="orphan-of-retry")
            results = [node for _, node in self.service.graph.neighbors(first.id, edge_type="receipt_of", direction="in")
                       if node.payload.get("effect") == "restart_recovery_result"]
        self.assertEqual([node.payload.get("launch_orphan_settled_receipt_id") for node in results], [receipt.id])
        self.assertNotEqual(first.id, second.id)
        self.service.registry.get(self.service._mission_row("orphan-of-retry")["run_id"]).wait(timeout_seconds=15)

    def test_orphan_run_with_a_process_row_is_refused(self):
        row, saved, handle = self._orphaned("orphan-recorded")
        self.service.registry.record(handle)
        with mock.patch.object(self.executor, "launch", side_effect=AssertionError("executor must not start")):
            with self.assertRaises(StorageError) as refused:
                self.service.retry_run("orphan-recorded")
        self.assertEqual(str(refused.exception), "storage.dispatch_retry_orphan_process_recorded")
        self._assert_unsettled("orphan-recorded", row, saved)

    def test_orphan_run_with_a_live_supervisor_is_refused(self):
        row, saved, _ = self._orphaned("orphan-live")
        with mock.patch.object(self.executor, "matching_supervisors", return_value=[object()]) as matching, \
                mock.patch.object(self.executor, "launch", side_effect=AssertionError("executor must not start")) as launch:
            with self.assertRaises(StorageError) as refused:
                self.service.retry_run("orphan-live")
        self.assertEqual(str(refused.exception), "storage.dispatch_retry_orphan_supervisor_live")
        self.assertEqual(matching.call_args.kwargs["run_node_id"], saved["run_id"])
        self.assertEqual(matching.call_args.kwargs["reservation_id"], saved["reservation_id"])
        launch.assert_not_called()
        self._assert_unsettled("orphan-live", row, saved)


class InterruptedRetryLaunchNativeTest(LaunchRetryNativeCase):
    """retry_run on a Build whose retried launch was interrupted after the
    executor started. The Build stays RECOVERY_REQUIRED on its earlier Run and
    the launch's claim stays reconciliation_required; retry releases it only
    when neither a process row nor a Run node owns that launch."""

    def _retry(self, label):
        # The earlier Run's supervisor is a fixture; no local file is read.
        with mock.patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY):
            return self.service.retry_run(label)

    def _process_recorded(self, run_id):
        with self.service.graph.transaction() as tx:
            return tx.conn.execute("SELECT 1 FROM process_registry WHERE workspace_id=%s AND run_node_id=%s",
                                   (tx.scope.workspace, run_id)).fetchone() is not None

    def test_a_launch_cut_before_its_run_is_released_and_dispatched_once(self):
        from psycopg.errors import QueryCanceled
        earlier, _, _ = failed(self.service, self.payload, "retry-cut")
        original, cut = ProjectGraph.put_node, []

        def canceled(graph, type, payload, provenance, **options):
            if type != "Run":
                return original(graph, type, payload, provenance, **options)
            cut.append(options.get("node_id"))
            raise QueryCanceled("canceling statement due to statement timeout")

        with mock.patch.object(ProjectGraph, "put_node", autospec=True, side_effect=canceled), \
                mock.patch.object(self.executor, "launch", wraps=self.executor.launch) as launch:
            with self.assertRaises(QueryCanceled):
                self._retry("retry-cut")
        self.assertEqual(launch.call_count, 1)
        saved = self._reservation("retry-cut")
        self.assertEqual(cut, [saved["run_id"]])
        self.assertIsNone(self.service.graph.get(saved["run_id"]))
        self.assertFalse(self._process_recorded(saved["run_id"]))
        row = self.service._mission_row("retry-cut")
        self.assertEqual((row["state"], row["run_id"]), ("RECOVERY_REQUIRED", earlier["run_id"]))
        self.assertEqual((saved["status"], saved["claim_status"]), ("reserved", "reconciliation_required"))
        self._exited("retry-cut", saved)

        with mock.patch.object(self.executor, "launch", wraps=self.executor.launch) as launch:
            view = self._retry("retry-cut")
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(view["state"], "RUNNING", view.get("blocked_reason"))
        current = self.service._mission_row("retry-cut")
        self.assertEqual(current["state"], "RUNNING")
        self.assertNotIn(current["run_id"], (earlier["run_id"], saved["run_id"]))
        old = self._released(saved["reservation_id"])
        self.assertEqual((old["status"], old["claim_status"]), ("aborted", "released"))
        [event] = self.service.graph.produced_events("retry-cut", kind="capacity.no_run_released")
        self.assertEqual({key: event.payload[key] for key in ("reservation_id", "run", "reason")},
                         {"reservation_id": saved["reservation_id"], "run": saved["run_id"],
                          "reason": "no_run_recorded"})
        # The interrupted retry's claim is settled by the release, the new one by its dispatch.
        with self.service.graph.transaction() as tx:
            first, second = prior_claims(tx, earlier["run_id"])
        settled = [node.payload.get("capacity_no_run_event_id") for _, node in self.service.graph.neighbors(
            first.id, edge_type="receipt_of", direction="in") if node.payload.get("effect") == "restart_recovery_result"]
        self.assertEqual(settled, [event.id])
        self.assertNotEqual(first.id, second.id)
        self.service.registry.get(current["run_id"]).wait(timeout_seconds=15)

    def test_a_launch_whose_process_was_recorded_keeps_blocking_retry(self):
        earlier, _, _ = failed(self.service, self.payload, "retry-owned")
        row, saved, handle = self._orphaned("retry-owned", dispatch=lambda: self._retry("retry-owned"))
        self.assertNotEqual(saved["run_id"], earlier["run_id"])
        self.service.registry.record(handle)
        with mock.patch.object(self.executor, "launch", side_effect=AssertionError("executor must not start")) as launch:
            with self.assertRaises(StorageError) as refused:
                self._retry("retry-owned")
        self.assertEqual(str(refused.exception), "storage.run_retry_launch_ownership_unresolved")
        launch.assert_not_called()
        self._assert_unsettled("retry-owned", row, saved)
        self.assertEqual(self.service.graph.produced_events("retry-owned", kind="capacity.no_run_released"), [])


if __name__ == "__main__":
    unittest.main()
