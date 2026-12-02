"""The resident driver retries failed turns and runs the progress pass.

Pass cases use the real Operator Brain on a disposable native graph with the
narrow service double and native job rows. Other native cases reuse the
review-blocked Mission and queued-Idea fixtures. All of them run on a
disposable PostgreSQL 18 cluster. Every case sets
AGENTOS_STATE_ROOT to a fresh temporary directory; nothing reads live state.
"""

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos import brain_progress, core_release
from agentos.brain import OperatorBrain
from agentos.brain_driver import BrainDriver
from agentos.policy import reset_store, set_value
from tests import test_brain_planning_native as planning_native
from tests import test_brain_semantic_recovery_native as semantic_native
from tests.support import load_scaled, wait_until
from tests.support_brain import ScriptedTransport, Service, proposal
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from agentos.storage.blobs import BlobStore
from agentos.storage import effect_guard


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


@contextmanager
def disposable_policy():
    """Point the policy store at a fresh state root for one test."""
    previous = os.environ.get("AGENTOS_STATE_ROOT")
    with tempfile.TemporaryDirectory(prefix="brain-progress-state-") as root:
        os.environ["AGENTOS_STATE_ROOT"] = root
        reset_store()
        try:
            yield Path(root)
        finally:
            if previous is None:
                os.environ.pop("AGENTOS_STATE_ROOT", None)
            else:
                os.environ["AGENTOS_STATE_ROOT"] = previous
            reset_store()


def after_prepare(brain, mutate):
    """Change authority once, between the pass's read and its commit."""
    real = brain._trust_provenance
    calls = []

    def observed(*args, **kwargs):
        result = real(*args, **kwargs)
        calls.append(1)
        if len(calls) == 1:
            mutate()
        return result
    return mock.patch.object(brain, "_trust_provenance", side_effect=observed)


def release_hold(*, age=3660, gated=True):
    from agentos.policy import policy_path
    path = policy_path().parent / "continuous-deploy.json"
    hold = {"commit": "a" * 40, "deployed": "b" * 40, "since": time.time() - age}
    if gated:
        hold["gated_commit"] = hold["commit"]
    path.write_text(json.dumps({core_release.IDLE_HOLD_KEY: hold}))
    return path


class movable_clock:
    """Let a test move the pass's clock forward without sleeping."""

    def __init__(self, case):
        self.moved, real_now = None, brain_progress._now
        case.enterContext(mock.patch.object(
            brain_progress, "_now", side_effect=lambda: self.moved or real_now()))

    def move(self, seconds):
        from datetime import datetime, timedelta, timezone
        self.moved = datetime.now(timezone.utc) + timedelta(seconds=seconds)


def events(graph, kind):
    return [node for node in graph.events_matching(kind=kind, limit=1000)]


SENTINEL = ("ERROR: relation \"agentos.jobs\" violates check SELECT * FROM "
            "job_attempts WHERE password='hunter2-SECRET-SENTINEL'")


def assert_no_sentinel(case, *texts):
    for text in texts:
        case.assertNotIn("hunter2", text)
        case.assertNotIn("SELECT", text)


class TurnBrain:
    """Digest-driven driver double whose turn fails a set number of times."""

    def __init__(self, failures=0, role=None):
        self.digest, self.runs, self.failures = "d0", 0, failures
        if role:
            self.role = role

    def sense(self):
        return {}, "world-" + self.digest

    def progress_digest(self, _state):
        return self.digest

    def run_progress_turn(self, *, observed_progress):
        self.runs += 1
        if self.runs <= self.failures:
            raise RuntimeError(f"transient failure {self.runs}")
        return {"status": "idle", "report": "ok", "turns": 1,
                "progress": {"after": observed_progress}}


class DriverRetryTest(unittest.TestCase):
    def driver(self, brain, *, base=0.01, limit=5):
        driver = BrainDriver(brain, interval=0.01)
        driver.retry_base_seconds, driver.retry_cap_seconds = base, base * 4
        driver.retry_limit = limit
        self.addCleanup(lambda: (driver.stop(), driver.join(timeout=load_scaled(2.0))))
        return driver

    def test_an_exception_does_not_suppress_the_next_tick(self):
        brain = TurnBrain(failures=1)
        driver = self.driver(brain)
        with contextlib.redirect_stderr(io.StringIO()):
            driver.start()
            wait_until(lambda: brain.runs >= 2 and driver.last()["status"] == "idle",
                       timeout=load_scaled(2.0), describe="failed turn was not retried",
                       evidence=driver.last)
        # The digest never changed and nothing woke the driver.
        self.assertEqual(brain.digest, "d0")
        self.assertEqual(driver.last()["report"], "ok")

    def test_repeated_failures_back_off_then_record_a_typed_reason(self):
        brain = TurnBrain(failures=10_000)
        driver = self.driver(brain, base=0.02, limit=3)
        started = []
        real = brain.run_progress_turn

        def timed(**kwargs):
            started.append(time.monotonic())
            return real(**kwargs)
        brain.run_progress_turn = timed
        with contextlib.redirect_stderr(io.StringIO()):
            driver.start()
            wait_until(lambda: driver.last().get("reason") == "turn_retry_exhausted",
                       timeout=load_scaled(3.0), evidence=driver.last)
            last = driver.last()
            self.assertEqual(last["code"], "brain.driver_retry_exhausted")
            self.assertEqual(last["failures"], 3)
            self.assertNotIn("transient failure", str(last))
            self.assertEqual(last["error_type"], "RuntimeError")
            runs = brain.runs
            time.sleep(0.2)
            # The exhausted state is not retried until progress or a wake.
            self.assertEqual(brain.runs, runs)
            self.assertEqual(runs, 3)
            gaps = [later - earlier for earlier, later in zip(started, started[1:])]
            self.assertGreaterEqual(gaps[0], 0.02)
            self.assertGreaterEqual(gaps[1], 0.04)
            brain.digest = "d1"
            wait_until(lambda: brain.runs > runs, timeout=load_scaled(2.0),
                       describe="new progress did not run a turn")
            driver.stop()
            driver.join(timeout=load_scaled(2.0))

    def test_failure_status_and_log_carry_no_exception_text(self):
        class Leaky(TurnBrain):
            def run_progress_turn(self, *, observed_progress):
                self.runs += 1
                raise RuntimeError(SENTINEL)

        brain, stderr = Leaky(), io.StringIO()
        driver = self.driver(brain, base=60.0)
        driver.startup_check = lambda: (_ for _ in ()).throw(RuntimeError(SENTINEL))
        with contextlib.redirect_stderr(stderr):
            driver.start()
            wait_until(lambda: driver.last()["status"] == "error",
                       timeout=load_scaled(2.0), evidence=driver.last)
            driver.stop()
            driver.join(timeout=load_scaled(2.0))
        last = driver.last()
        assert_no_sentinel(self, str(last), stderr.getvalue())
        self.assertEqual((last["code"], last["error_type"]),
                         ("brain.driver_turn_failed", "RuntimeError"))
        self.assertRegex(last["location"], r"^test_brain_progress\.py:\d+:run_progress_turn$")
        self.assertIn("brain.driver_startup_failed: RuntimeError at", stderr.getvalue())
        self.assertIn("brain.driver_turn_failed: RuntimeError at", stderr.getvalue())

    def test_failure_before_the_limit_reports_a_scheduled_retry(self):
        brain = TurnBrain(failures=10_000)
        driver = self.driver(brain, base=60.0, limit=5)
        with contextlib.redirect_stderr(io.StringIO()):
            driver.start()
            wait_until(lambda: driver.last()["status"] == "error",
                       timeout=load_scaled(2.0), evidence=driver.last)
            last = driver.last()
            self.assertEqual(last["code"], "brain.driver_turn_failed")
            self.assertEqual(last["reason"], "turn_retry_scheduled")
            self.assertEqual(last["retry_in_seconds"], 60.0)
            time.sleep(0.1)
            self.assertEqual(brain.runs, 1)
            driver.wake_up()
            wait_until(lambda: brain.runs == 2, timeout=load_scaled(2.0))
            driver.stop()
            driver.join(timeout=load_scaled(2.0))

    def test_progress_pass_runs_on_ticks_whose_turn_is_suppressed(self):
        brain = TurnBrain(role="operator")
        summary = {"status": "idle", "actions": [], "skipped": [
            {"step": "fill_capacity", "target_key": "capacity", "reason": "capacity_full"}]}
        with mock.patch("agentos.brain_progress.run_pass", return_value=summary) as passes:
            driver = self.driver(brain)
            driver.start()
            wait_until(lambda: passes.call_count >= 5, timeout=load_scaled(2.0))
        self.assertEqual(brain.runs, 1)
        state, world = passes.call_args.args[1:]
        self.assertEqual((state, world), ({}, "world-d0"))
        self.assertEqual(driver.last()["progress_pass"]["skipped"][0]["reason"], "capacity_full")

    def test_a_pass_action_resenses_before_the_turn(self):
        brain = TurnBrain(role="operator")
        acted = {"status": "acted", "skipped": [], "actions": [
            {"step": "fill_capacity", "target_key": "plan:x", "status": "acted"}]}

        def progressed(_brain, _state, _world):
            brain.digest = "d-after-pass"
            return acted
        observed = []
        real = brain.run_progress_turn
        brain.run_progress_turn = lambda **kwargs: (observed.append(kwargs), real(**kwargs))[1]
        with mock.patch("agentos.brain_progress.run_pass", side_effect=progressed):
            driver = self.driver(brain)
            driver.start()
            wait_until(lambda: observed, timeout=load_scaled(2.0))
        self.assertEqual(observed[0]["observed_progress"], "d-after-pass")


class Crash(BaseException):
    """Stands in for the process stopping at one exact point."""


class NativeJobs:
    """Durable-job double over the native job store.

    The progress pass reads live jobs, occupancy and accepted effects from
    storage, so jobs are real native rows. Acceptance runs the effect guard
    inside the accepting transaction, as ServiceJobs does; nothing launches.
    The hooks let a test fail or race one acceptance.
    """

    def __init__(self, graph, database, *, settling_service):
        from agentos.storage.job_views import JobViews
        from agentos.storage.jobs import JobStore
        self.graph, self.blobs = graph, graph.blobs
        # Native reconciliation settles through a real service's Idea queue;
        # built on first use, since most tests never reconcile.
        self.settling_service, self.service = settling_service, None
        self.store = JobStore(database, self.blobs)
        self.views = JobViews(self.graph, self.blobs)
        self.accepted, self.failures = 0, []
        self.before_accept = self.after_accept = None

    def accept(self, job_id, kind, request, meta=None):
        with self.graph.transaction() as tx:
            effect_guard.check("job.accept:" + kind, request, job_id)
            self.store.accept_locked(tx.conn, tx.scope, tx.project, job_id=job_id, kind=kind,
                                     request=dict(request), meta=meta)
        self.accepted += 1

    def submit(self, *, kind, request, meta=None, stream_dir=None, launch=True):
        if self.failures:
            raise self.failures.pop(0)
        job_id = f"job-{self.accepted + 1}"
        if self.before_accept is not None:
            hook, self.before_accept = self.before_accept, None
            hook()
        # As ServiceJobs: the accepting principal is the request's actor.
        self.accept(job_id, kind, {**request, "actor": str(self.graph.scope.principal)})
        if self.after_accept is not None:
            hook, self.after_accept = self.after_accept, None
            hook()
        return job_id

    def get(self, job_id):
        return self.views.read(job_id)

    def snapshot(self):
        # Oldest first with each request, as the in-memory double listed them.
        return [self.get(job["job_id"]) for job in reversed(self.views.read())]

    def launch(self, job_id):
        pass

    def finish(self, job_id, *, result=None, error_code=None):
        """Claim the queued job and settle it with a result or an error."""
        scope, project = self.graph.scope, self.graph.project
        job = self.get(job_id)
        claim = self.store.claim(scope, project, job_id, expected_version=job["version"])
        self.store.finish(scope, project, job_id, claim["token"], result=result, error_code=error_code)

    def finish_all(self, *, error_code=None):
        """Settle every queued job: done, or failed with ``error_code``."""
        for job in self.snapshot():
            if job["status"] == "queued":
                self.finish(job["job_id"], result=None if error_code else {}, error_code=error_code)

    def reconcile_job(self, job_id, *, expected_version):
        from agentos.storage.planning_reconciliation import reconcile
        self.service = self.service or self.settling_service()
        return reconcile(self, job_id, expected_version=expected_version)


class ProgressPassTest(NativeGraphCase):
    def setUp(self):
        # Named, not super(): AnsweredAuthorizationDriverTest borrows this setUp.
        NativeGraphCase.setUp(self)
        self.enterContext(mock.patch(
            "agentos.storage.runtime_health.disk_floor_bytes", return_value=0))
        self.state_root = self.enterContext(disposable_policy())
        # Policy writes record their Event on the graph the state root names.
        self.configure_native_state(self.state_root)
        set_value("brain.enabled", True, "test")
        self.repo = self.root / "repo"
        self.repo.mkdir()
        # Settled planning results and job requests are read through the blobs.
        self.graph.blobs = BlobStore(self.root / "blobs")
        self.transport = ScriptedTransport()
        self.service = Service(self.graph, {"claude": self.transport})
        self.jobs = NativeJobs(self.graph, self.database, settling_service=self.make_service)
        self.brain = OperatorBrain(self.service, self.repo, jobs=self.jobs)
        self.clock = movable_clock(self)

    def mission_row(self, mission_id, state):
        """The native Mission row the pass reads for occupancy, in ``state``."""
        from agentos.storage.workflow import creation_body, record_creation
        exists = self.admin.execute("SELECT 1 FROM agentos.missions WHERE workspace_id=%s AND id=%s",
                                    (self.scope.workspace, mission_id)).fetchone()
        if exists is None:
            goal = self.graph.require(mission_id).payload.get("goal") or "fixture mission"
            with self.database.transaction(self.scope) as conn:
                record_creation(conn, self.scope, self.project, creation_body(
                    self.project, mission_id, goal, {"conversation_id": None, "decision_id": None}))
        self.admin.execute("UPDATE agentos.missions SET state=%s WHERE workspace_id=%s AND id=%s",
                           (state, self.scope.workspace, mission_id))

    def board(self, *rows):
        """Missions on the Brain's board, each with its native row."""
        self.service.missions = [dict(row) for row in rows]
        for row in rows:
            self.mission_row(row["mission_id"], row["state"])

    def move_first(self, state):
        """Move the board's first Mission, and its native row, to ``state``."""
        row = self.service.missions[0]
        row["state"] = state
        self.mission_row(row["mission_id"], state)

    def no_jobs(self):
        self.assertEqual(self.jobs.snapshot(), [])

    def later(self, seconds):
        self.clock.move(seconds)

    def restart(self):
        self.brain = OperatorBrain(self.service, self.repo, jobs=self.jobs)

    def idea(self, text):
        return self.graph.put_node("Idea", {
            "text": text, "status": "queued",
            "repository_root": str(self.repo.resolve())}, {"creator": "brian"})

    def mission(self, goal):
        return self.graph.put_node("Mission", {
            "goal": goal, "repository": {"root": str(self.repo.resolve())}},
            {"creator": "test"})

    def authorize(self):
        command = self.brain.conversational_intent("/delegate-approvals")
        answer = self.graph.put_node(
            "Answer", {"choice": "authorize", "approver": "brian"},
            {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, command["decision_id"], "answers")

    def assigned(self, *nodes):
        self.brain.nudge("Complete only " + " ".join(node.id for node in nodes))
        self.authorize()

    def tick(self):
        state, world = self.brain.sense()
        return brain_progress.run_pass(self.brain, state, world)

    def planned(self):
        return [job["request"]["idea_id"] for job in self.jobs.snapshot()
                if job["kind"] == "plan_queued_idea"]

    def payloads(self, kind):
        return [node.payload for node in self.graph.events_matching(kind=kind, limit=1000)]

    def skips(self, reason=None):
        return [payload for payload in self.payloads(brain_progress.SKIP_KIND)
                if reason is None or payload["reason"] == reason]

    def released(self):
        return [payload["reason"] for payload in self.payloads(brain_progress.RELEASE_KIND)]

    def test_free_capacity_plans_exactly_the_next_goal_idea_once(self):
        set_value("admission.max_concurrent_per_repo", 2, "test")
        first, second = self.idea("First queued work"), self.idea("Second queued work")
        running = self.mission("Work already in flight")
        self.board({"mission_id": running.id, "state": "RUNNING"})
        self.assigned(first, second, running)

        summary = self.tick()

        self.assertEqual(self.planned(), [first.id])
        self.assertEqual([row["status"] for row in summary["actions"]], ["acted"])
        self.assertTrue(summary["actions"][0]["effect_bound"])
        action = self.graph.require(summary["actions"][0]["event_id"])
        self.assertEqual(action.payload["action"], "plan_queued")
        self.assertEqual(action.payload["authorization_mode"], "goal_delegated")
        claim = self.graph.require(summary["actions"][0]["claim_id"])
        self.assertEqual(claim.payload["observed"]["idea_digest"], first.digest)
        [effect] = self.payloads(brain_progress.EFFECT_KIND)
        self.assertEqual((effect["claim_id"], effect["effect_id"]), (claim.id, "job-1"))

        again = self.tick()

        self.assertEqual(self.planned(), [first.id])
        self.assertEqual(again["actions"], [])
        self.assertEqual(again["skipped"][0]["reason"], "capacity_full")

    def test_release_drain_holds_all_new_work_and_reports_commit_then_resumes(self):
        idea = self.idea("Assigned work waiting for release")
        self.assigned(idea)
        path = release_hold()
        state, world = self.brain.sense()
        with mock.patch.object(self.service, "start_run", create=True) as launch:
            summary = brain_progress.run_pass(self.brain, state, world)
        launch.assert_not_called()
        self.assertEqual(self.planned(), [])
        self.assertEqual(summary["actions"], [])
        skips = self.skips("release_drain")
        self.assertEqual({row["target_key"] for row in skips}, {
            "capacity", "approval_candidates", "repair_candidates", "resume_approved_repairs"})
        brief = brain_progress.status_brief(state, summary, digest=world, at="now")
        self.assertEqual(brief["next_action"], {
            "code": "wait_for_release", "target": "a" * 40, "held_minutes": 61})
        self.assertIn("Holding new work for release " + "a" * 40, brief["report"])
        self.assertIn("held 61 minutes", brief["report"])
        self.assertEqual(brain_progress._stopped(summary), [])
        path.unlink()  # The release driver's live tick clears the hold.
        resumed = self.tick()
        self.assertEqual(self.planned(), [idea.id])
        self.assertFalse(any(row["reason"] == "release_drain" for row in resumed["skipped"]))

    def test_young_ungated_absent_and_disabled_holds_leave_planning_eligible(self):
        for case in ("young", "ungated", "absent", "disabled"):
            with self.subTest(case=case):
                idea = self.idea("Queued work: " + case)
                self.assigned(idea)
                path = release_hold(age=60 if case == "young" else 3660,
                                    gated=case != "ungated")
                if case == "absent":
                    path.unlink()
                set_value(core_release.DRAIN_KEY, 0 if case == "disabled" else 3600, "test")
                summary = self.tick()
                self.assertIn(idea.id, self.planned(), summary)
                self.assertFalse(any(row["reason"] == "release_drain" for row in summary["skipped"]))
                self.jobs.finish_all()

    def test_an_open_planning_breaker_launches_no_new_planning(self):
        # Plan A4, 2026-10-30: planning kept failing on a dead engine.
        engine = brain_progress._planning_engine(self.brain)
        now = brain_progress._now().timestamp()
        for n in range(3):
            # Native rows finish now, inside the breaker's window like the
            # failures one to three minutes ago they stand for.
            self.jobs.accept(f"failed-{n}", "new_idea", {"idea_id": "earlier"}, meta={"engine": engine})
            self.jobs.finish(f"failed-{n}", error_code="oracle.transport_unavailable")
        queued = self.idea("Queued work")
        self.assigned(queued)

        summary = self.tick()

        self.assertEqual(self.planned(), [])
        self.assertEqual([(row["target_key"], row["reason"]) for row in summary["skipped"]
                          if row["reason"] == "dependency_open"], [(f"engine:{engine}", "dependency_open")])
        with mock.patch("agentos.planning_breaker.enabled", return_value=False):
            self.tick()
        self.assertEqual(self.planned(), [queued.id], "the policy flag turns the breaker off")

    def test_an_idea_outside_the_goal_is_never_planned(self):
        inside, outside = self.idea("Assigned work"), self.idea("Unassigned work")
        self.assigned(inside)
        for _ in range(3):
            self.tick()
            self.jobs.finish_all()
        self.assertEqual(self.planned(), [inside.id])
        keys = [payload["target_key"] for payload in self.payloads(brain_progress.CLAIM_KIND)]
        self.assertEqual(keys, [f"plan:{inside.id}"])
        self.assertNotIn(outside.id, str(self.payloads("operator_brain.action")))

    def test_without_a_grant_the_pass_records_why_and_does_nothing(self):
        idea = self.idea("Assigned work")
        self.brain.nudge(f"Complete only {idea.id}")
        self.tick()
        self.tick()
        self.no_jobs()
        self.assertEqual(self.payloads(brain_progress.CLAIM_KIND), [])
        recorded = self.skips("authorization_required")
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["detail"]["action_class"], "plan_queued")
        self.assertEqual(self.payloads("operator_brain.decision"), [])

    def pause_brain(self):
        set_value("brain.enabled", False, "test")

    def replace_goal(self):
        self.brain.nudge("A different goal with no targets")

    def pause_goal(self):
        goal = self.brain._intent_node()
        self.brain._event("operator_brain.goal_lifecycle", {
            "repo_root": self.brain.repo_root, "goal_id": goal.id,
            "action": "pause", "report": "Goal pause."}, goal.id)

    def test_authority_moving_before_the_claim_stops_the_action(self):
        for mutate, reason in ((self.pause_brain, "brain_disabled"),
                               (self.replace_goal, "goal_changed"),
                               (self.pause_goal, "goal_inactive")):
            with self.subTest(reason=reason):
                self.setUp()
                idea = self.idea("Assigned work")
                self.assigned(idea)
                with after_prepare(self.brain, mutate):
                    summary = self.tick()
                self.no_jobs()
                self.assertEqual(summary["actions"], [])
                self.assertEqual(self.payloads(brain_progress.CLAIM_KIND), [])
                self.assertEqual([row["target_key"] for row in self.skips(reason)],
                                 [f"plan:{idea.id}"])

    def test_preconditions_changing_after_the_claim_stop_the_effect(self):
        def new_head():
            head = self.graph.head_of(self.target.id)
            revision = self.graph.put_node("Idea", {**dict(head.payload), "text": "Edited"},
                                           {"creator": "brian"})
            self.graph.put_edge(revision.id, head.id, "supersedes")

        def take_last_slot():
            self.move_first("RUNNING")

        for mutate, reason in ((self.pause_brain, "brain_disabled"),
                               (self.replace_goal, "goal_changed"),
                               (self.pause_goal, "goal_inactive"),
                               (new_head, "idea_changed"),
                               (take_last_slot, "capacity_full")):
            with self.subTest(reason=reason):
                self.setUp()
                set_value("admission.max_concurrent_per_repo", 1, "test")
                self.target, self.other = self.idea("Assigned work"), self.mission("Other work")
                self.board({"mission_id": self.other.id, "state": "DRAFT_READY"})
                self.assigned(self.target, self.other)
                self.jobs.before_accept = mutate

                summary = self.tick()

                self.no_jobs()
                self.assertEqual([(row["status"], row["effect_bound"], row["refusal"])
                                  for row in summary["actions"]],
                                 [("failure", False, reason)], summary)
                self.assertEqual(len(self.payloads(brain_progress.CLAIM_KIND)), 1)
                self.assertEqual(self.payloads(brain_progress.EFFECT_KIND), [])
                self.assertEqual(self.released(), [reason])

    def resume_brain(self):
        set_value("brain.enabled", True, "test")

    def resume_goal(self):
        goal = self.brain._intent_node()
        self.brain._event("operator_brain.goal_lifecycle", {
            "repo_root": self.brain.repo_root, "goal_id": goal.id,
            "action": "resume", "report": "Goal resume."}, goal.id)

    def test_precondition_refusals_do_not_use_up_attempts(self):
        set_value("admission.max_concurrent_per_repo", 1, "test")
        target, other = self.idea("Assigned work"), self.mission("Other work")
        self.board({"mission_id": other.id, "state": "DRAFT_READY"})
        self.assigned(target, other)

        def take_slot():
            self.move_first("RUNNING")

        def free_slot():
            self.move_first("DRAFT_READY")

        for hour, (refuse, restore) in enumerate(((self.pause_brain, self.resume_brain),
                                                  (self.pause_brain, self.resume_brain),
                                                  (self.pause_goal, self.resume_goal),
                                                  (take_slot, free_slot), (take_slot, free_slot))):
            self.later(3600 * hour)
            self.jobs.before_accept = refuse
            self.tick()
            restore()
            self.no_jobs()
        self.later(3600 * 5)

        summary = self.tick()

        self.assertEqual([row["status"] for row in summary["actions"]], ["acted"], summary)
        self.assertEqual(self.planned(), [target.id])
        self.assertEqual(sorted(self.released()), ["brain_disabled", "brain_disabled",
                                                   "capacity_full", "capacity_full",
                                                   "goal_inactive"])
        self.assertTrue(all(payload["attempt"] is False
                            for payload in self.payloads(brain_progress.RELEASE_KIND)))

    def counts(self):
        return {kind.rsplit("_", 1)[-1]: len(self.payloads(kind)) for kind in (
            brain_progress.CLAIM_KIND, brain_progress.RELEASE_KIND, brain_progress.OUTCOME_KIND,
            brain_progress.SKIP_KIND, "operator_brain.decision", "operator_brain.action")}

    def test_a_recurring_race_writes_bounded_records_and_recovers(self):
        set_value("admission.max_concurrent_per_repo", 1, "test")
        target, other = self.idea("Assigned work"), self.mission("Other work")
        self.board({"mission_id": other.id, "state": "DRAFT_READY"})
        self.assigned(target, other)

        def race():
            # Another actor takes the last slot between observation and
            # acceptance, then frees it again before the next tick.
            self.move_first("RUNNING")

        for _ in range(25):
            self.jobs.before_accept = race
            self.tick()
            self.move_first("DRAFT_READY")
        after_race = self.counts()
        self.later(brain_progress.REFUSAL_BACKOFF_SECONDS + 1)
        for _ in range(25):
            self.jobs.before_accept = race
            self.tick()
            self.move_first("DRAFT_READY")
        after_backoff = self.counts()
        # Persistent, unchanged state is refused before any claim is written.
        self.move_first("RUNNING")
        for minutes in range(25):
            self.later(3600 + 60 * minutes)
            self.tick()
        unchanged = self.counts()
        print(f"\nrecurring refusal records: after 25 races {after_race}; "
              f"after backoff {after_backoff}; 25 unchanged ticks {unchanged}")
        self.assertEqual((after_race["claim"], after_race["release"], after_race["outcome"]),
                         (1, 1, 1))
        self.assertEqual((after_backoff["claim"], after_backoff["release"],
                          after_backoff["outcome"]), (2, 2, 2))
        self.assertEqual((unchanged["claim"], unchanged["release"], unchanged["outcome"]),
                         (2, 2, 2))
        self.assertLessEqual(unchanged["skip"], 4)
        self.no_jobs()

        self.move_first("DRAFT_READY")
        self.jobs.before_accept = None  # The race stops.
        self.later(3 * 3600)
        summary = self.tick()

        self.assertEqual([row["status"] for row in summary["actions"]], ["acted"], summary)
        self.assertEqual(self.planned(), [target.id])

    def test_capacity_lowered_before_acceptance_is_refused(self):
        set_value("admission.max_concurrent_per_repo", 2, "test")
        target, running = self.idea("Assigned work"), self.mission("Running work")
        self.board({"mission_id": running.id, "state": "RUNNING"})
        self.assigned(target, running)
        self.jobs.before_accept = lambda: set_value(
            "admission.max_concurrent_per_repo", 1, "test")

        summary = self.tick()

        self.assertEqual([row.get("refusal") for row in summary["actions"]], ["capacity_full"])
        self.no_jobs()
        self.assertEqual(self.released(), ["capacity_full"])

    def test_stale_recovery_rechecks_an_acceptance_that_lands_before_commit(self):
        idea = self.crash_before_dispatch()
        self.later(brain_progress.STALE_CLAIM_SECONDS + 60)
        real, calls = brain_progress._Pass.existing_effect, []

        def accepted_meanwhile(pass_, candidate, since):
            found = real(pass_, candidate, since)
            calls.append(found)
            if len(calls) == 1:
                # Another actor's planning job lands after this first read.
                self.jobs.submit(kind="plan_queued_idea",
                                 request={"idea_id": idea.id, "engine": "codex"})
            return found
        with mock.patch.object(brain_progress._Pass, "existing_effect", accepted_meanwhile):
            self.tick()

        self.assertEqual(calls, [None, "job-1"])
        self.assertEqual(self.planned(), [idea.id])
        [effect] = self.payloads(brain_progress.EFFECT_KIND)
        self.assertEqual((effect["binding"], effect["effect_id"]), ("reconciled", "job-1"))
        self.assertEqual(self.released(), [])

    def test_exception_text_never_reaches_records_or_the_return_value(self):
        sentinel = SENTINEL
        idea = self.idea("Assigned work")
        self.assigned(idea)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with mock.patch.object(self.brain, "_execute",
                                   side_effect=RuntimeError(sentinel)):
                effect_failed = self.tick()
            with mock.patch.object(brain_progress._Pass, "fill_capacity",
                                   side_effect=RuntimeError(sentinel)):
                pass_failed = self.tick()
        recorded = [dict(node.payload) for node in self.graph.nodes_of_type("Event", limit=1000)]
        assert_no_sentinel(self, str(effect_failed), str(pass_failed), str(recorded),
                           stderr.getvalue())
        self.assertEqual((pass_failed["code"], pass_failed["error_type"]),
                         ("brain.progress_pass_failed", "RuntimeError"))
        [outcome] = self.payloads(brain_progress.OUTCOME_KIND)
        self.assertEqual(outcome["code"], "brain.progress_effect_failed")
        self.assertIn("brain.progress_pass_failed: RuntimeError at", stderr.getvalue())

    def test_lost_worker_is_reconciled_before_its_idea_is_planned_again(self):
        idea = self.idea("Work whose planning worker was lost")
        self.assigned(idea)
        # Another actor's planning job ended with an unknown outcome before
        # the worker claimed the Idea, so the Idea head never changed.
        job_id = self.jobs.submit(kind="plan_queued_idea",
                                  request={"idea_id": idea.id, "engine": "codex"})
        self.jobs.finish(job_id, error_code="worker_outcome_unknown")

        first = self.tick()

        self.assertEqual([row["step"] for row in first["actions"]], ["reconcile_planning"])
        self.assertEqual(self.planned(), [idea.id])
        self.assertIn({"step": "fill_capacity", "target_key": f"plan:{idea.id}",
                       "reason": "reconciling_this_tick"}, first["skipped"])

        second = self.tick()

        self.assertEqual([row["step"] for row in second["actions"]], ["fill_capacity"])
        self.assertEqual(self.planned(), [idea.id, idea.id])

    def test_grant_revoked_after_the_claim_releases_it_without_a_card(self):
        idea = self.idea("Assigned work")
        self.assigned(idea)
        real_claim = brain_progress._Pass.claim

        def claim_then_revoke(pass_, candidate, evidence):
            result = real_claim(pass_, candidate, evidence)
            # A second answer on the grant leaves it without its one owner answer.
            decision = next(node for node in self.graph.nodes_of_type("Decision", limit=100)
                            if node.payload.get("kind") == "operator_brain.goal_delegation")
            answer = self.graph.put_node("Answer", {"choice": "reject", "approver": "brian"},
                                         {"creator": "brian", "channel": "browser"})
            self.graph.put_edge(answer.id, decision.id, "answers")
            return result
        with mock.patch.object(brain_progress._Pass, "claim", claim_then_revoke):
            summary = self.tick()

        self.assertEqual([row.get("refusal") for row in summary["actions"]],
                         ["authorization_required"])
        self.no_jobs()
        self.assertEqual(self.released(), ["authorization_required"])
        cards = [node for node in self.graph.nodes_of_type("Decision", limit=100)
                 if node.payload.get("kind") == "operator_brain.authorization"]
        self.assertEqual(cards, [])
        self.assertEqual(self.brain._pending_authorizations(), [])

    def test_paused_brain_stops_the_pass_on_the_next_tick(self):
        idea = self.idea("Assigned work")
        self.assigned(idea)
        set_value("brain.enabled", False, "test")
        summary = self.tick()
        self.assertEqual(summary, {"status": "inactive", "reason": "brain_disabled"})
        self.no_jobs()
        self.assertEqual(self.skips(), [])

    def crash_before_dispatch(self):
        """Claim one goal Idea, stop the process before dispatch, restart."""
        idea = self.idea("Assigned work")
        self.assigned(idea)
        with mock.patch.object(self.brain, "_execute", side_effect=Crash()):
            with self.assertRaises(Crash):
                self.tick()
        self.restart()
        return idea

    def test_crash_before_dispatch_releases_after_the_bound_and_retries_once(self):
        idea = self.crash_before_dispatch()

        pending = self.tick()

        self.no_jobs()
        self.assertIn("claim_pending", [row["reason"] for row in pending["skipped"]])
        self.later(brain_progress.STALE_CLAIM_SECONDS + 60)

        retried = self.tick()

        self.assertEqual(self.released(), ["stale_without_effect"])
        self.assertEqual([row["status"] for row in retried["actions"]], ["acted"])
        self.assertEqual(self.planned(), [idea.id])
        self.assertEqual(len(self.payloads(brain_progress.CLAIM_KIND)), 2)
        self.jobs.finish_all()
        self.later(2 * brain_progress.STALE_CLAIM_SECONDS)
        self.tick()
        self.assertEqual(self.planned(), [idea.id])

    def test_crash_after_acceptance_never_creates_a_second_effect(self):
        idea = self.idea("Assigned work")
        self.assigned(idea)
        self.jobs.after_accept = lambda: (_ for _ in ()).throw(Crash())
        with self.assertRaises(Crash):
            self.tick()
        self.restart()
        self.jobs.finish_all()
        for seconds in (0, 2 * brain_progress.STALE_CLAIM_SECONDS):
            self.later(seconds)
            summary = self.tick()
            self.assertEqual(summary["actions"], [])
        self.assertEqual(self.planned(), [idea.id])
        self.assertEqual(len(self.payloads(brain_progress.CLAIM_KIND)), 1)
        self.assertEqual(self.skips("effect_accepted")[0]["target_key"], f"plan:{idea.id}")

    def test_stale_claim_never_plans_over_another_actors_running_job(self):
        idea = self.crash_before_dispatch()
        # Another actor's planning job for the same Idea head is still running.
        self.jobs.submit(kind="plan_queued_idea", request={"idea_id": idea.id, "engine": "codex"})
        self.later(brain_progress.STALE_CLAIM_SECONDS + 60)

        for _ in range(3):
            self.tick()

        self.assertEqual(self.planned(), [idea.id])
        self.assertEqual(len(self.payloads(brain_progress.CLAIM_KIND)), 1)

    def test_transient_failure_releases_and_a_later_tick_retries(self):
        idea = self.idea("Assigned work")
        self.assigned(idea)
        self.jobs.failures.append(RuntimeError("database briefly unavailable"))

        first = self.tick()

        self.assertEqual(first["actions"][0]["effect_bound"], False)
        self.no_jobs()
        self.assertEqual(len(self.released()), 1)

        second = self.tick()

        self.assertEqual([row["status"] for row in second["actions"]], ["acted"])
        self.assertEqual(self.planned(), [idea.id])
        self.assertEqual(len(self.payloads(brain_progress.CLAIM_KIND)), 2)

    def test_a_target_gets_at_most_two_claims(self):
        idea = self.idea("Assigned work")
        self.assigned(idea)
        self.jobs.failures.extend([RuntimeError("down"), RuntimeError("still down")])
        for _ in range(4):
            self.tick()
        self.no_jobs()
        self.assertEqual(len(self.payloads(brain_progress.CLAIM_KIND)), 2)
        self.assertTrue(self.skips("attempts_exhausted"))

    def test_requeued_idea_family_gets_a_bounded_number_of_plans(self):
        idea = self.idea("Assigned work")
        self.assigned(idea)
        heads = [idea]
        for _ in range(brain_progress.PLAN_ATTEMPTS + 1):
            self.tick()
            self.jobs.finish_all(error_code="planning.invalid_proposal")
            requeued = self.idea("Assigned work")
            self.graph.put_edge(requeued.id, heads[-1].id, "supersedes")
            heads.append(requeued)
        self.assertEqual(self.planned(), [head.id for head in heads[:brain_progress.PLAN_ATTEMPTS]])
        self.assertEqual([row["target_key"] for row in self.skips("plan_attempts_exhausted")],
                         [f"plan:{heads[brain_progress.PLAN_ATTEMPTS].id}"])
        self.assertEqual(self.skips("plan_attempts_exhausted")[0]["detail"], {"attempts": 2})

    def settled_plan(self, idea, mission, *, conversation=False):
        """Run the real dispatch, then seed its result in the disposable job store."""
        summary = self.tick()
        self.assertEqual(summary["actions"][-1]["status"], "acted", summary)
        job = self.jobs.snapshot()[-1]
        self.assertEqual(job["request"]["idea_id"], idea.id)
        result = {"state": "SPEC_READY", "mission_id": mission.id}
        if conversation:
            root = self.graph.put_node("Conversation", {"status": "waiting"}, {"creator": "test"})
            self.graph.put_edge(root.id, idea.id, "derived_from")
            answered = self.graph.put_node("Conversation", {"status": "proposed"}, {"creator": "test"})
            self.graph.put_edge(answered.id, root.id, "supersedes")
            self.graph.put_edge(answered.id, mission.id, "proposes")
            # The planner asked a question: the result names only the Conversation.
            result = {"conversation_id": root.id}
        self.jobs.finish(job["job_id"], result=result)

    def planning_attempts(self, idea):
        return brain_progress._Pass(
            self.brain, self.brain._active_intent_node(), {}, "fixture").plan_attempts(idea)

    def partial_follow_up(self, idea, mission):
        follow_up = self.graph.put_node("Idea", {
            **dict(idea.payload),
            "requirements": [{"id": "R1", "text": "First piece"},
                             {"id": "R2", "text": "Remaining piece"}],
            "delivered_requirements": ["R1"], "open_requirements": ["R2"],
            "delivery_source_mission": mission.id,
        }, {"creator": "agentos", "source_mission": mission.id})
        self.graph.put_edge(follow_up.id, idea.id, "supersedes")
        return follow_up

    def test_delivery_exempts_only_its_associated_claim(self):
        self.make_service()
        for evidence in ("merged", "conversation", "requirements", "payload_only", "unlinked"):
            with self.subTest(evidence=evidence):
                idea = self.idea("Work with delivery evidence: " + evidence)
                self.assigned(idea)
                # Even two claims on the exact same Idea retain the failed attempt.
                self.jobs.failures.append(RuntimeError("planning failed"))
                with contextlib.redirect_stderr(io.StringIO()):
                    self.tick()
                mission = self.graph.put_node("Mission", {
                    "goal": "Delivered piece", "repository": {"root": str(self.repo.resolve())},
                    **({"state": "MERGED"} if evidence == "payload_only" else {}),
                }, {"creator": "test"})
                self.settled_plan(idea, mission, conversation=evidence == "conversation")
                self.assertEqual(self.planning_attempts(idea), 2)
                if evidence in {"merged", "conversation"}:
                    self.mission_row(mission.id, "MERGED")
                elif evidence == "requirements":
                    idea = self.partial_follow_up(idea, mission)
                elif evidence == "payload_only":
                    self.mission_row(mission.id, "FAILED")
                else:
                    # Delivery elsewhere in the family cannot forgive this plan.
                    idea = self.partial_follow_up(idea, self.mission("Another plan's delivery"))
                expected = 2 if evidence in {"payload_only", "unlinked"} else 1
                self.assertEqual(self.planning_attempts(idea), expected)

    def test_partial_delivery_follow_up_dispatches_then_two_failed_plans_exhaust_family(self):
        self.make_service()
        first = self.idea("Deliver the whole scope")
        self.assigned(first)
        first_mission = self.mission("First piece")
        self.settled_plan(first, first_mission)
        second = self.idea("Deliver the whole scope")
        self.graph.put_edge(second.id, first.id, "supersedes")
        second_mission = self.mission("Second piece")
        self.settled_plan(second, second_mission, conversation=True)
        self.assertEqual(self.planning_attempts(second), 2)

        self.mission_row(first_mission.id, "MERGED")
        follow_up = self.partial_follow_up(second, second_mission)
        self.assertEqual(self.planning_attempts(follow_up), 0)
        self.assertFalse(any(row["observed"]["idea_id"] == follow_up.id
                             for row in self.payloads(brain_progress.CLAIM_KIND)))
        goal = self.brain._active_intent_node().id
        decisions = [node.id for node in self.graph.nodes_of_type("Decision", limit=100)]
        self.assertEqual(self.tick()["actions"][-1]["status"], "acted")
        self.assertEqual(self.planned(), [first.id, second.id, follow_up.id])
        self.assertEqual(self.brain._active_intent_node().id, goal)
        self.assertEqual([node.id for node in self.graph.nodes_of_type("Decision", limit=100)], decisions)

        # The delivered ledger persists, but each later failed plan still counts.
        for attempt in range(2):
            self.jobs.finish_all(error_code="planning.invalid_proposal")
            requeued = self.graph.put_node("Idea", dict(follow_up.payload), {"creator": "agentos"})
            self.graph.put_edge(requeued.id, follow_up.id, "supersedes")
            follow_up = requeued
            self.assertEqual(self.planning_attempts(follow_up), attempt + 1)
            summary = self.tick()
        self.assertEqual(summary["actions"], [])
        self.assertEqual(self.skips("plan_attempts_exhausted")[-1]["target_key"], f"plan:{follow_up.id}")
        self.assertEqual(self.skips("plan_attempts_exhausted")[-1]["detail"], {"attempts": 2})
        self.assertEqual(len(self.planned()), 4)

    def test_plans_lost_to_the_platform_do_not_spend_plan_attempts(self):
        # 2026-10-24/25: restarts cut every planning turn of four Ideas and
        # spent both attempts; a lost turn is retried, within an allowance.
        idea = self.idea("Assigned work")
        self.assigned(idea)
        heads = [idea]
        limit = brain_progress.PLAN_ATTEMPTS + brain_progress.PLATFORM_LOSS_ALLOWANCE
        for _ in range(limit + 1):
            self.tick()
            self.jobs.finish_all(error_code="planning.reconciled_without_proposal")
            requeued = self.idea("Assigned work")
            self.graph.put_edge(requeued.id, heads[-1].id, "supersedes")
            heads.append(requeued)
        self.assertEqual(self.planned(), [head.id for head in heads[:limit]])
        self.assertEqual([row["target_key"] for row in self.skips("plan_attempts_exhausted")],
                         [f"plan:{heads[limit].id}"])

    def test_unknown_planning_outcome_is_reconciled_once(self):
        for failure in (None, RuntimeError("reconcile refused")):
            with self.subTest(failure=failure):
                self.setUp()
                release_hold()
                idea = self.idea("Work with a lost planning outcome")
                # The pass reads unknown outcomes from the native job rows.
                self.jobs.accept("job-1", "plan_queued_idea",
                                 {"idea_id": idea.id, "actor": str(self.scope.principal)})
                self.jobs.finish("job-1", error_code="worker_outcome_unknown")
                job = self.jobs.get("job-1")
                self.assertTrue(job["reconciliation_required"])
                self.brain.jobs = SimpleNamespace(
                    get=mock.Mock(return_value=dict(job)), snapshot=lambda: [dict(job)],
                    reconcile_job=mock.Mock(
                        side_effect=failure,
                        return_value={"disposition": "fenced_without_proposal"}))
                self.brain.nudge(f"Finish {idea.id}")

                first = self.tick()

                self.brain.jobs.reconcile_job.assert_called_once_with(
                    "job-1", expected_version=job["version"])
                [reconcile] = [row for row in first["actions"]
                               if row["step"] == "reconcile_planning"]
                self.assertEqual(reconcile["status"],
                                 "acted" if failure is None else "failure")
                for _ in range(3):
                    self.tick()
                # A success is never repeated; a failure is retried once on a later tick.
                expected = 1 if failure is None else brain_progress.CLAIM_ATTEMPTS
                self.assertEqual(self.brain.jobs.reconcile_job.call_count, expected)

    def test_assistant_role_never_runs_the_pass(self):
        assistant = OperatorBrain(self.service, self.repo, role="assistant")
        self.assertIsNone(brain_progress.run_pass(assistant, {}, "world"))

    def test_corrective_message_names_blocked_criteria_and_findings(self):
        mission = self.graph.put_node("Mission", {
            "goal": "Fix it", "repository": {"root": str(self.repo.resolve())},
            "success_criteria": ["Receipts serialize", "Guards reject"]}, {"creator": "test"})
        message = brain_progress.corrective_message(self.brain, mission.id, {
            "blockers": ["criterion_unverified.2", "score_threshold.correctness"],
            "evidence": {"review_id": "R1", "findings": ["The guard is mocked."],
                         "analysis": "The proof never runs the real guard."}})
        self.assertIn("criterion_unverified.2: Guards reject", message)
        self.assertIn("- score_threshold.correctness", message)
        self.assertIn("The guard is mocked.", message)
        self.assertIn("The proof never runs the real guard.", message)
        self.assertLessEqual(len(message), brain_progress.MESSAGE_LIMIT)


class _NativePolicy:
    def setUp(self):
        root = self.enterContext(disposable_policy())
        super().setUp()
        # Policy writes record their Event on the graph the state root names.
        NativeGraphCase.configure_native_state(self, root)
        set_value("brain.enabled", True, "test")
        self.clock = movable_clock(self)

    def later(self, seconds):
        self.clock.move(seconds)

    def mission_claim_releases(self):
        from agentos.brain_delegation import EFFECT_CLAIM_RELEASED
        return self.payloads(EFFECT_CLAIM_RELEASED)

    def tick(self):
        state, world = self.brain.sense()
        return brain_progress.run_pass(self.brain, state, world)

    def payloads(self, kind):
        return [node.payload for node in self.graph.events_matching(kind=kind, limit=100)]

    def skipped(self, reason):
        return [payload["target_key"] for payload in self.payloads(brain_progress.SKIP_KIND)
                if payload["reason"] == reason]

    def released(self):
        return [payload["reason"] for payload in self.payloads(brain_progress.RELEASE_KIND)]

    def before_submit(self, mutate):
        """Change one fact after the claim commits, just before job acceptance."""
        real, pending = self.jobs.submit, [mutate]

        def submit(**kwargs):
            if pending:
                pending.pop()()
            return real(**kwargs)
        return mock.patch.object(self.jobs, "submit", side_effect=submit)


class CorrectiveReplyNativeTest(_NativePolicy, semantic_native.BrainSemanticRecoveryNativeTest):
    """A review-blocked Mission under an owner maintenance grant."""

    def setUp(self):
        super().setUp()
        # The fixture has no live run registry, so the service cannot observe
        # a retained candidate. Only this observation is replaced; the grant,
        # trust, claim and reply paths are the real ones.
        self.hint = mock.patch.object(self.service, "recovery_hint", return_value={
            "recommended_action": "replan", "reason": "Fixture: review blocked a retained candidate."})

    def replies(self):
        return [job for job in self.jobs.snapshot() if job["kind"] == "reply"]

    def assert_no_reply(self, reason):
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.payloads(brain_progress.EFFECT_KIND), [])
        self.assertEqual(self.released(), [reason])
        self.assertEqual(self.planner.calls, [])

    def reply_once(self):
        """Run one tick that must accept exactly one corrective reply job."""
        self.planner.turns.append({'kind': 'proposal', 'text': 'Correct the recorded review defects',
                                   'mission': self.body('Correct UUID serialization and prove real guards')})
        with self.hint:
            summary = self.tick()
        acted = [row for row in summary["actions"] if row["step"] == "corrective_reply"]
        self.assertEqual([(row["status"], row["effect_bound"]) for row in acted],
                         [("acted", True)], summary)
        self.assertEqual(len(self.replies()), 1)
        job_id = self.replies()[0]["job_id"]
        wait_until(lambda: self.jobs.get(job_id)["status"] in {"done", "error"}, timeout=30)
        return acted[0], job_id

    def test_blocked_review_gets_exactly_one_corrective_reply(self):
        acted, job_id = self.reply_once()

        [effect] = self.payloads(brain_progress.EFFECT_KIND)
        self.assertEqual((effect["effect"], effect["effect_id"]), ("job.accept:reply", job_id))
        message = self.jobs.get(job_id)["request"]["message"]
        self.assertIn("criterion:1: Native receipt metadata can be serialized", message)
        self.assertIn("criterion:2: Real guards reject unauthorized recovery", message)
        self.assertIn(semantic_native.UUID_FINDING, message)
        self.assertIn(semantic_native.GUARD_FINDING, message)
        action = self.graph.require(acted["event_id"])
        self.assertEqual(action.payload["goal_delegation"]["decision_id"], self.grant_id)

        with self.hint:
            again = self.tick()

        self.assertEqual([row for row in again["actions"] if row["step"] == "corrective_reply"], [])
        self.assertEqual(len(self.replies()), 1)
        self.assertEqual(len(self.payloads(brain_progress.CLAIM_KIND)), 1)

    def test_no_reply_unless_the_recovery_hint_recommends_a_replan(self):
        summary = self.tick()
        self.assertEqual(summary["actions"], [])
        self.assertEqual(self.skipped("recovery_not_replan"), ["reply:" + self.mission.id])
        self.no_operational_jobs()

    def test_release_drain_still_sends_corrective_reply(self):
        release_hold()
        self.reply_once()
        self.assertEqual(set(self.skipped("release_drain")), {
            "capacity", "approval_candidates", "repair_candidates", "resume_approved_repairs"})

    def test_revoked_grant_between_read_and_claim_sends_no_reply(self):
        revoke = lambda: self.brain.conversational_intent('/revoke-maintenance ' + self.grant_id)
        with self.hint, after_prepare(self.brain, revoke):
            summary = self.tick()
        self.assertEqual(summary["actions"], [])
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.skipped("grant_revoked"), ["reply:" + self.mission.id])
        self.no_operational_jobs()

    def test_revoked_grant_before_the_pass_records_authorization_required(self):
        self.brain.conversational_intent('/revoke-maintenance ' + self.grant_id)
        with self.hint:
            self.tick()
        self.assertEqual(self.skipped("authorization_required"), ["reply:" + self.mission.id])
        self.assertEqual(self.replies(), [])
        self.assertFalse(self.brain._pending_authorizations())

    def assert_resumed_reply(self, releases=1):
        """A refused reply released its Mission claim, so a later tick replies once."""
        self.assertEqual(len(self.mission_claim_releases()), releases)
        self.reply_once()

    def test_revoked_grant_after_the_claim_stops_reply_then_a_new_grant_replies(self):
        revoke = lambda: self.brain.conversational_intent('/revoke-maintenance ' + self.grant_id)
        with self.hint, self.before_submit(revoke):
            self.tick()
        self.assert_no_reply("grant_revoked")
        card = self.brain.conversational_intent('/delegate-maintenance ' + self.mission.id)
        self.service.answer_decision(decision_id=card['decision_id'], choice='authorize',
                                     approver=str(self.scope.principal), channel='browser')
        self.later(brain_progress.REFUSAL_BACKOFF_SECONDS + 1)
        self.assert_resumed_reply()

    def test_paused_brain_after_the_mission_claim_releases_it_and_resumes(self):
        with self.hint, self.before_submit(lambda: set_value("brain.enabled", False, "test")):
            self.tick()
        self.assert_no_reply("brain_disabled")
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.effect_claimed')), 1)
        for hour in (1, 2):  # Repeated pauses do not use up the attempts.
            self.later(3600 * hour)
            set_value("brain.enabled", True, "test")
            with self.hint, self.before_submit(lambda: set_value("brain.enabled", False, "test")):
                self.tick()
        self.assertEqual(self.released(), ["brain_disabled"] * 3)
        set_value("brain.enabled", True, "test")
        self.later(3 * 3600)
        self.assert_resumed_reply(releases=3)

    def test_crash_between_the_mission_claim_and_reply_acceptance_recovers_once(self):
        with self.hint, mock.patch.object(self.jobs, "submit", side_effect=Crash()):
            with self.assertRaises(Crash):
                self.tick()
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.effect_claimed')), 1)
        self.assertEqual(self.replies(), [])
        with self.hint:
            pending = self.tick()
        self.assertIn("claim_pending", [row["reason"] for row in pending["skipped"]])
        self.later(brain_progress.STALE_CLAIM_SECONDS + 60)
        self.assertEqual(self.mission_claim_releases(), [])

        self.reply_once()

        self.assertEqual(self.released(), ["stale_without_effect"])
        self.assertEqual(len(self.mission_claim_releases()), 1)

    def test_concurrent_model_claim_survives_a_refused_progress_reply(self):
        state, world = self.brain.sense()
        row = next(item for item in state['missions'] if item['mission_id'] == self.mission.id)
        real = self.service.claim_operator_brain_action

        def model_claims_first(**kwargs):
            # A model turn claims the same Mission version on another thread.
            worker = threading.Thread(target=lambda: real(
                mission_id=self.mission.id, mission_version=row['version'],
                world_digest=world, action='reply', actor=self.brain.actor))
            worker.start()
            worker.join()
            return real(**kwargs)
        with self.hint, mock.patch.object(self.service, "claim_operator_brain_action",
                                          side_effect=model_claims_first):
            summary = self.tick()

        self.assertEqual([row["status"] for row in summary["actions"]], ["duplicate"], summary)
        self.assertEqual(self.mission_claim_releases(), [])
        [model_claim] = self.graph.events_matching(kind='operator_brain.effect_claimed')
        again = real(mission_id=self.mission.id, mission_version=row['version'],
                     world_digest=world, action='reply', actor=self.brain.actor)
        self.assertEqual((again["status"], again["claim_id"]), ("duplicate", model_claim.id))
        self.assertEqual(self.replies(), [])

    def test_grant_revoked_after_the_claim_opens_no_card(self):
        real_claim = brain_progress._Pass.claim

        def claim_then_revoke(pass_, candidate, evidence):
            result = real_claim(pass_, candidate, evidence)
            self.brain.conversational_intent('/revoke-maintenance ' + self.grant_id)
            return result
        with self.hint, mock.patch.object(brain_progress._Pass, "claim", claim_then_revoke):
            summary = self.tick()

        self.assertEqual([row.get("refusal") for row in summary["actions"]],
                         ["authorization_required"])
        self.assertEqual(self.released(), ["authorization_required"])
        self.assertEqual(self.graph.events_matching(kind='operator_brain.effect_claimed'), [])
        self.assertFalse(self.brain._pending_authorizations())
        self.no_operational_jobs()

    def test_changed_goal_after_the_claim_stops_reply_acceptance(self):
        with self.hint, self.before_submit(lambda: self.brain.nudge('Something else entirely')):
            self.tick()
        self.assert_no_reply("goal_changed")

    def test_moved_conversation_head_after_the_claim_stops_reply_acceptance(self):
        def revise():
            head = self.graph.head_of(self.view['conversation_id'])
            revision = self.graph.put_node('Conversation', dict(head.payload), {'creator': 'brian'})
            self.graph.put_edge(revision.id, head.id, 'supersedes')
        with self.hint, self.before_submit(revise):
            self.tick()
        self.assert_no_reply("conversation_changed")

    def test_pause_before_the_mission_claim_writes_no_effect_claim(self):
        real = self.service.claim_operator_brain_action

        def claim(**kwargs):
            set_value("brain.enabled", False, "test")
            return real(**kwargs)
        with self.hint, mock.patch.object(self.service, "claim_operator_brain_action",
                                          side_effect=claim):
            self.tick()
        self.assertEqual(self.graph.events_matching(kind='operator_brain.effect_claimed'), [])
        self.assert_no_reply("brain_disabled")


class GoalCorrectiveReplyNativeTest(CorrectiveReplyNativeTest):
    """The ordinary Goal grant covers a failed Build it planned."""

    def body(self, goal):
        body = super().body(goal)
        body["writable_paths"] = ["src/receipts.py"]
        return body

    def setUp(self):
        super().setUp()
        self.brain.conversational_intent('/revoke-maintenance ' + self.grant_id)
        idea = self.graph.put_node("Idea", {"text": "Repair receipt handling", "status": "planned",
            "repository": {"root": str(self.repo)}}, {"creator": str(self.scope.principal)})
        self.graph.put_edge(self.view["conversation_id"], idea.id, "derived_from")
        self.brain.nudge("Complete the repair Idea " + idea.id)
        goal = self.brain._active_intent_node()
        self.brain._event("operator_brain.action", {"action": "plan_queued", "status": "success",
            "standing_intent_id": goal.id, "target": {"idea_id": idea.id, "engine": "claude"},
            "result": {"mission_id": self.mission.id}}, goal.id)
        card = self.brain.conversational_intent('/delegate-approvals')
        self.grant_id = card["decision_id"]
        self.service.answer_decision(decision_id=self.grant_id, choice="authorize",
            approver=str(self.scope.principal), channel="browser")
        from agentos import block_remedy
        row = self.service._mission_row(self.mission.id)
        self.remedy = block_remedy.offer(self.service, self.mission.id,
            row={**row, "blocked_reason": "overseer blocked: criterion:1;criterion:2"})
        self.assertIsNotNone(self.remedy)

    def test_goal_reply_acceptance_withdraws_remedy_and_second_pass_adds_no_claim(self):
        from agentos import block_remedy, brain_delegation
        acted, job_id = self.reply_once()
        job = self.jobs.get(job_id)
        self.assertEqual(job["status"], "done", job)
        event = self.graph.require(acted["event_id"])
        self.assertEqual(event.payload["action_class"], "corrective_reply")
        self.assertEqual(event.payload["goal_delegation"]["decision_id"], self.grant_id)
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, event))
        message = job["request"]["message"]
        for expected in (self.head, semantic_native.UUID_FINDING, semantic_native.GUARD_FINDING,
                         "Native receipt metadata can be serialized", "Real guards reject unauthorized recovery",
                         "smallest fix", "test exercising each finding", "writable paths", "exclusions and limits"):
            self.assertIn(expected, message)
        self.assertEqual(set(job["request"]), {"conversation_id", "message", "actor"})
        self.assertIsNone(block_remedy.open_card(self.graph, self.mission.id))
        answers = [node for _, node in self.graph.neighbors(self.remedy.id, edge_type="answers", direction="in")]
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0].payload["choice"], "withdrawn")
        self.assertIn(job_id, answers[0].payload["reason"])
        reply_claims = [row for row in self.payloads(brain_progress.CLAIM_KIND)
                        if row["step"] == brain_progress.STEP_REPLY]
        self.assertEqual([row["target_key"] for row in reply_claims], ["reply:" + self.mission.id])
        with self.hint:
            again = self.tick()
        self.assertFalse([row for row in again["actions"] if row["step"] == brain_progress.STEP_REPLY])
        self.assertEqual(len(self.replies()), 1)
        # The ready successor can receive its own approve_ready claim at
        # approve:<successor mission>:<version>; only reply claims are fenced here.
        self.assertEqual([row for row in self.payloads(brain_progress.CLAIM_KIND)
                          if row["step"] == brain_progress.STEP_REPLY], reply_claims)

    def test_no_candidate_records_skip_and_leaves_remedy_open(self):
        from agentos import block_remedy
        empty_run = self.graph.put_node("Run", dict(self.run.payload), {"creator": "fixture", "mission": self.mission.id})
        self.graph.put_edge(self.mission.id, empty_run.id, "executed_as")
        self.graph.put_edge(empty_run.id, self.review.id, "reviewed_by")
        # Reopen with a command, then use the fixture's observation-only
        # launch/verify/review path to fail the run without retained evidence.
        self.service._command(self.mission.id, "APPROVED", trigger="retry_run", drive_effects=False)
        self.advance(self.mission.id, ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                     ("REVIEWING", "review_begin"),
                     ("FAILED", "overseer_blocked", "overseer blocked: criterion:1"), run_id=empty_run.id)
        with self.hint:
            self.tick()
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.payloads(brain_progress.CLAIM_KIND), [])
        self.assertEqual(self.skipped("candidate_not_retained"), ["reply:" + self.mission.id])
        self.assertIsNotNone(block_remedy.open_card(self.graph, self.mission.id))

    def test_full_review_findings_are_quoted_without_diagnosis_truncation(self):
        finding = "Detailed finding " + "x" * 1800
        findings = [f"{number}: {finding}" for number in range(26)]
        review = self.graph.put_node("Review", {**self.review.payload, "findings": findings,
            "analysis": "A full analysis " + "z" * 17000}, {"creator": "fixture-reviewer"})
        self.graph.put_edge(self.run.id, review.id, "reviewed_by")
        message = brain_progress.corrective_message(self.brain, self.mission.id, {
            "evidence": {"run_id": self.run.id, "findings": [findings[0][:1000]], "findings_truncated": True}})
        for finding in findings:
            self.assertIn(finding, message)
        self.assertIn(review.payload["analysis"], message)
        self.assertIn(self.head, message)


class QueuedPlanNativeTest(_NativePolicy, planning_native.PlanningCapabilitiesNativeTest):
    """A queued goal Idea under an owner delegation grant.

    The fixture has no routable automatic engine, so every planning attempt
    ends with an unknown worker outcome. That exercises planning, exact
    reconciliation and the claim lifecycle through real native jobs.
    """

    def plans(self):
        return [job for job in self.jobs.snapshot() if job["kind"] == "plan_queued_idea"]

    def ordinary_ready_build(self):
        from tests.test_service_loop import StubEngine
        from tests.test_submit_spec import _git
        from agentos.engine_health import record_canary_event
        _git(self.repo, 'update-ref', 'refs/remotes/origin/main', _git(self.repo, 'rev-parse', 'HEAD'))
        adapter = StubEngine("mkdir -p docs\nprintf 'Widget\\n' > docs/widget.md\n"
                            "git add docs/widget.md\ngit -c user.name=fixture -c user.email=fixture@test commit -qm widget")
        adapter.engine_id = 'claude'
        adapter.effective_model = lambda model: model
        adapter.effective_effort = lambda effort: effort
        self.service.engines['claude'] = adapter
        record_canary_event(self.graph, {'engine': 'claude', 'passed': True,
                                        'observed_at': time.time(), 'latency_ms': 0})
        planned = self.start(planning_native.ready())
        mission_id = planned['result']['mission_id']
        self.identities.bind_checkout(self.scope.workspace, self.service.registry.host,
                                      self.graph.require(mission_id).payload['repository']['root'], self.project)
        self.addCleanup(self.service._native_reconcile.__self__.artifact_recorder.close)
        self.assertTrue(self.service.show(mission_id)['spec_readiness']['ready'])
        calls = len(self.brain_provider.calls)
        self.brain_provider.responses.clear()
        return mission_id, calls

    def test_ready_ordinary_build_starts_once_without_a_brain_turn(self):
        from concurrent.futures import ThreadPoolExecutor
        mission_id, calls = self.ordinary_ready_build()
        state, world = self.brain.sense()
        with ThreadPoolExecutor(max_workers=2) as passes:
            summary = list(passes.map(lambda _: brain_progress.run_pass(self.brain, state, world), range(2)))
        view = self.service.show(mission_id)
        self.assertEqual(view['state'], 'RUNNING', (summary, view.get('blocked_reason')))
        self.assertEqual(self.service.registry.get(view['run_id']).wait(timeout_seconds=10)['status'], 'succeeded')
        restarted = OperatorBrain(self.service, self.repo, transport='brain-fixture', jobs=self.jobs)
        state, world = restarted.sense()
        brain_progress.run_pass(restarted, state, world)
        self.assertEqual(self.service.show(mission_id)['run_id'], view['run_id'])
        self.assertEqual(len(self.brain_provider.calls), calls)

    def test_restart_after_ordinary_approval_uses_existing_dispatch_once(self):
        mission_id, calls = self.ordinary_ready_build()
        with mock.patch.object(self.brain, '_start_approved', side_effect=Crash()):
            with self.assertRaises(Crash):
                self.tick()
        self.assertEqual(self.service.show(mission_id)['state'], 'APPROVED')
        restarted = OperatorBrain(self.service, self.repo, transport='brain-fixture', jobs=self.jobs)
        self.assertEqual(restarted.service.dispatch_queued(), [mission_id])
        view = self.service.show(mission_id)
        self.assertEqual(self.service.registry.get(view['run_id']).wait(timeout_seconds=10)['status'], 'succeeded')
        self.assertEqual(restarted.service.dispatch_queued(), [])
        self.assertEqual(len(self.brain_provider.calls), calls)

    def test_release_drain_holds_ready_approval_then_clearing_it_resumes(self):
        mission_id, calls = self.ordinary_ready_build()
        state, world = self.brain.sense()
        goal = self.graph.require(self.goal['id'])
        # These holds leave the real ready approval candidate unchanged.
        for case in ('absent', 'young', 'ungated', 'disabled'):
            path = release_hold(age=60 if case == 'young' else 3660, gated=case != 'ungated')
            if case == 'absent':
                path.unlink()
            set_value(core_release.DRAIN_KEY, 0 if case == 'disabled' else 3600, 'test')
            with self.subTest(case=case):
                run = brain_progress._Pass(self.brain, goal, state, world)
                self.assertEqual([row.observed['mission_id'] for row in run.approval_candidates()], [mission_id])
        set_value(core_release.DRAIN_KEY, 3600, 'test')
        path = release_hold()
        summary = self.tick()
        self.assertEqual(self.service.show(mission_id)['state'], 'SPEC_READY', summary)
        self.assertFalse(summary['actions'])
        self.assertEqual({row['target_key'] for row in summary['skipped']}, {
            'capacity', 'approval_candidates', 'repair_candidates', 'resume_approved_repairs'})
        path.unlink()
        resumed = self.tick()
        view = self.service.show(mission_id)
        self.assertEqual(view['state'], 'RUNNING', resumed)
        self.assertEqual(self.service.registry.get(view['run_id']).wait(timeout_seconds=10)['status'], 'succeeded')
        self.assertEqual(len(self.brain_provider.calls), calls)

    def test_corrected_goal_plan_uses_the_same_approval_and_start_grant(self):
        original, calls = self.ordinary_ready_build()
        self.planner.turns.append(planning_native.ready())
        corrected = self.service.reply(conversation_id=self.service.show(original)['conversation_id'],
            message='Preserve the complete outcome and publish the corrected draft.',
            actor=str(self.scope.principal))
        successor = corrected['mission_id']
        self.assertNotEqual(successor, original)
        self.assertTrue(self.service.show(successor)['spec_readiness']['ready'])
        summary = self.tick()
        view = self.service.show(successor)
        self.assertEqual(view['state'], 'RUNNING', (summary, view.get('blocked_reason')))
        self.assertEqual(self.service.registry.get(view['run_id']).wait(timeout_seconds=10)['status'], 'succeeded')
        self.assertEqual(len(self.brain_provider.calls), calls)

    def test_ordinary_approval_keeps_unready_and_judgment_cases_out(self):
        from copy import deepcopy
        self.start(planning_native.ready())
        state, world = self.brain.sense()
        cases = ({'spec_readiness': {'ready': False}}, {'planning_continuation': {'message': 'Replan'}})
        for changed in cases:
            with self.subTest(changed=changed):
                observed = deepcopy(state)
                observed['missions'][0].update(changed)
                run = brain_progress._Pass(self.brain, self.graph.require(self.goal['id']), observed, world)
                self.assertEqual(list(run.approval_candidates()), [])
        # 2026-11-04: an advisory low-success shape no longer waits for a model
        # turn; the quick pass approves it and records why.
        observed = deepcopy(state)
        observed['missions'][0].update(
            {'spec_readiness': {'ready': True, 'checks': [{'id': 'spec_shape', 'status': 'advisory-findings'}]}})
        run = brain_progress._Pass(self.brain, self.graph.require(self.goal['id']), observed, world)
        (candidate,) = run.approval_candidates()
        self.assertEqual(candidate.proposal['spec_shape_rationale'], brain_progress.QUICK_PASS_SHAPE_RATIONALE)
        self.assertNotIn('\n', brain_progress.QUICK_PASS_SHAPE_RATIONALE)

    def test_retrospective_card_does_not_block_exact_delegated_approval(self):
        from agentos import brain_trust
        from agentos.service import MissionService
        mission_id, calls = self.ordinary_ready_build()
        state, world = self.brain.sense()
        state['open_decisions'] = [{'decision_id': 'retrospective',
                                   'kind': 'operator_brain.trust_ratification'}]
        for kind in ('mission_approval', 'unknown', None):
            with self.subTest(kind=kind):
                required = {**state, 'open_decisions': [*state['open_decisions'], {'kind': kind}]}
                run = brain_progress._Pass(self.brain, self.graph.require(self.goal['id']), required, world)
                self.assertEqual(list(run.approval_candidates()), [])
        # Ceremonial delivery cards carry one fixed answer and never hold an approval
        # (2026-10-29: an old PR's auto_merge_blocked card held a new Build 39 minutes).
        self.assertEqual(brain_progress.NON_BLOCKING_CARD_KINDS
                         - {brain_trust.RATIFICATION_KIND, brain_progress.TRANSPORT_NOTICE_KIND},
                         set(MissionService.CEREMONY_AUTO_ANSWER_CHOICES))
        # A transport notice reports an outage the Brain fails over from (2026-11-04).
        for kind in (*MissionService.CEREMONY_AUTO_ANSWER_CHOICES, brain_progress.TRANSPORT_NOTICE_KIND):
            with self.subTest(kind=kind):
                ceremonial = {**state, 'open_decisions': [*state['open_decisions'], {'kind': kind}]}
                run = brain_progress._Pass(self.brain, self.graph.require(self.goal['id']), ceremonial, world)
                self.assertEqual([c.observed['mission_id'] for c in run.approval_candidates()], [mission_id])
        summary = brain_progress.run_pass(self.brain, state, world)
        view = self.service.show(mission_id)
        self.assertEqual(view['state'], 'RUNNING', summary)
        self.assertEqual(self.service.registry.get(view['run_id']).wait(timeout_seconds=10)['status'], 'succeeded')
        self.assertEqual(len(self.brain_provider.calls), calls)

    def test_brain_ask_holds_only_the_build_it_names(self):
        from agentos import brain_trust
        mission_id, _ = self.ordinary_ready_build()
        state, world = self.brain.sense()
        (row,) = [r for r in state['missions'] if r['mission_id'] == mission_id]
        ask = {'decision_id': 'missing', 'kind': brain_trust.AUTHORIZATION_KIND}

        def candidates(**named):
            observed = {**state, 'open_decisions': [{**ask, **named}]}
            run = brain_progress._Pass(self.brain, self.graph.require(self.goal['id']), observed, world)
            return [c.observed['mission_id'] for c in run.approval_candidates()]

        # 2026-11-05: Brain asks about other Builds held every ready Build for hours.
        self.assertEqual(candidates(mission_id='other-build'), [mission_id])
        self.assertEqual(candidates(target={'conversation_id': 'other-conversation'}), [mission_id])
        # An ask about this Build or its conversation still holds it, and an
        # ask that names nothing holds every approval.
        self.assertEqual(candidates(mission_id=mission_id), [])
        self.assertEqual(candidates(target={'mission_id': mission_id}), [])
        self.assertTrue(row.get('conversation_id'))
        self.assertEqual(candidates(target={'conversation_id': row['conversation_id']}), [])
        self.assertEqual(candidates(), [])
        # Other card kinds keep holding every approval.
        self.assertEqual(candidates(kind='mission_approval', mission_id='other-build'), [])

    def test_cards_older_than_the_goal_grant_answer_do_not_block_approval(self):
        from datetime import datetime, timedelta, timezone
        from agentos import brain_delegation
        mission_id, _ = self.ordinary_ready_build()
        state, world = self.brain.sense()
        goal = self.graph.require(self.goal['id'])
        grant = next(iter(brain_delegation._grant_decisions(
            self.graph, actor=self.brain.actor, goal_id=goal.id)))
        answer = brain_delegation._owner_answer(self.graph, grant, actor=self.brain.actor)
        cards = {name: self.graph.put_node('Decision', {'kind': 'mission_approval', 'question': name},
                                           {'creator': self.brain.actor})
                 for name in ('before_request', 'between', 'at_answer', 'after')}
        answered = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
        times = {grant.id: answered - timedelta(minutes=5), answer.id: answered,
                 cards['before_request'].id: answered - timedelta(minutes=10),
                 cards['between'].id: answered - timedelta(minutes=1),
                 cards['at_answer'].id: answered, cards['after'].id: answered + timedelta(minutes=1)}
        created = brain_progress._created
        stamped = lambda node: times.get(node.id) or created(node)

        def candidates(*names, observed=None):
            run = brain_progress._Pass(self.brain, goal, {**(observed or state), 'open_decisions': [
                {'decision_id': cards[name].id, 'kind': 'mission_approval'} for name in names]}, world)
            return [c.observed['mission_id'] for c in run.approval_candidates()]

        before = {node.id: (node.payload, self.graph.neighbors(node.id, edge_type='answers', direction='in'))
                  for node in cards.values()}
        with mock.patch.object(brain_progress, '_created', stamped):
            self.assertEqual(candidates('before_request', 'between'), [mission_id])
            for name in ('at_answer', 'after'):
                with self.subTest(name=name):
                    self.assertEqual(candidates('between', name), [])
            # Ceremonial exceptions still hold at or after the grant.
            run = brain_progress._Pass(self.brain, goal, {**state, 'open_decisions': [
                {'decision_id': cards['after'].id, 'kind': 'auto_merge_blocked'}]}, world)
            self.assertEqual([c.observed['mission_id'] for c in run.approval_candidates()], [mission_id])
            # Unknown cards and unavailable grant evidence never bypass a block.
            run = brain_progress._Pass(self.brain, goal, {**state, 'open_decisions': [
                {'decision_id': 'missing', 'kind': 'mission_approval'}]}, world)
            self.assertEqual(list(run.approval_candidates()), [])
            with mock.patch.object(brain_delegation, '_require_grant',
                                   side_effect=brain_delegation.DelegationError('brain.delegation.not_authorized')):
                self.assertEqual(candidates('before_request'), [])
            with mock.patch.object(brain_progress, '_created', lambda node: (
                    datetime.min.replace(tzinfo=timezone.utc) if node.id == answer.id else stamped(node))):
                self.assertEqual(candidates('before_request'), [])
        after = {node.id: (self.graph.require(node.id).payload,
                           self.graph.neighbors(node.id, edge_type='answers', direction='in'))
                 for node in cards.values()}
        self.assertEqual(after, before)
        self.assertEqual(self.service.show(mission_id)['state'], 'SPEC_READY')

    def test_pause_between_ordinary_approval_preparation_and_claim_prevents_effect(self):
        planned = self.start(planning_native.ready())
        with after_prepare(self.brain, lambda: self.brain.conversational_intent('/pause')):
            summary = self.tick()
        self.assertEqual(self.service.show(planned['result']['mission_id'])['state'], 'SPEC_READY', summary)
        self.assertEqual(self.payloads(brain_progress.EFFECT_KIND), [])

    def assert_no_plan(self, reason):
        self.assertEqual(self.plans(), [])
        self.assertEqual(self.payloads(brain_progress.EFFECT_KIND), [])
        self.assertEqual(self.released(), [reason])

    def test_pass_plans_once_and_reconciles_its_unknown_outcome_once(self):
        self.grant()

        first = self.tick()

        self.assertEqual([(row["step"], row["effect_bound"]) for row in first["actions"]],
                         [("fill_capacity", True)], first)
        self.assertEqual(len(self.plans()), 1)
        [effect] = self.payloads(brain_progress.EFFECT_KIND)
        self.assertEqual(effect["effect_id"], self.plans()[0]["job_id"])
        settled = self.settle(self.plans()[0]["job_id"])
        self.assertTrue(settled["reconciliation_required"], settled)

        second = self.tick()

        self.assertEqual([(row["step"], row["status"], row["effect_bound"])
                          for row in second["actions"]],
                         [("reconcile_planning", "acted", True)], second)
        self.assertEqual(self.jobs.get(settled["job_id"])["version"], settled["version"] + 1)
        for _ in range(3):
            self.assertEqual(self.tick()["actions"], [])
        self.assertEqual(len(self.plans()), 1)
        self.assertEqual(sorted(p["target_key"] for p in self.payloads(brain_progress.CLAIM_KIND)),
                         sorted(["plan:" + self.idea,
                                 f"reconcile:{settled['job_id']}:{settled['version']}"]))
        self.assertEqual(self.skipped("effect_accepted"), ["plan:" + self.idea])

    def test_paused_brain_after_the_claim_stops_plan_acceptance(self):
        self.grant()
        with self.before_submit(lambda: set_value("brain.enabled", False, "test")):
            self.tick()
        self.assert_no_plan("brain_disabled")

    def test_changed_goal_after_the_claim_stops_plan_acceptance(self):
        self.grant()
        with self.before_submit(lambda: self.brain.nudge('Plan nothing for now')):
            self.tick()
        self.assert_no_plan("goal_changed")

    def test_changed_idea_head_after_the_claim_stops_plan_acceptance(self):
        self.grant()

        def revise():
            head = self.graph.head_of(self.idea)
            revision = self.graph.put_node('Idea', {**dict(head.payload), 'text': 'Edited text'},
                                           {'creator': str(self.scope.principal)})
            self.graph.put_edge(revision.id, head.id, 'supersedes')
        with self.before_submit(revise):
            self.tick()
        self.assert_no_plan("idea_changed")

    def two_idea_goal(self):
        """A goal and grant naming this fixture's Idea and one more."""
        other = self.service.queue_idea('Document another fixture', str(self.repo), 'brian')['id']
        goal = self.brain.nudge(f'Plan {self.idea} {other}')
        decision, _ = planning_native.brain_delegation.create_decision(
            self.graph, goal=self.graph.require(goal['id']), idea_ids=[self.idea, other],
            repo_root=self.brain.repo_root, repository_identity=self.brain._repository_identity(),
            brain_epoch=2, actor=self.brain.actor)
        self.service.answer_decision(decision_id=decision.id, choice='authorize',
                                     approver=str(self.scope.principal), channel='browser')
        return other

    def test_lost_worker_is_reconciled_before_its_idea_is_planned_again(self):
        self.grant()
        # Another actor's job loses its worker before it claims the Idea.
        job_id = self.jobs.submit(kind='plan_queued_idea',
                                  request={'idea_id': self.idea, 'engine': 'claude'})
        settled = self.settle(job_id)
        self.assertTrue(settled["reconciliation_required"], settled)
        self.assertEqual(self.graph.head_of(self.idea).id, self.idea)

        first = self.tick()

        self.assertEqual([row["step"] for row in first["actions"]], ["reconcile_planning"], first)
        self.assertEqual(len(self.plans()), 1)

        second = self.tick()

        self.assertEqual([row["step"] for row in second["actions"]], ["fill_capacity"], second)
        self.assertEqual(len(self.plans()), 2)
        for job in self.plans():
            self.settle(job["job_id"])

    def test_old_active_job_behind_newer_terminal_jobs_holds_its_slot(self):
        set_value("admission.max_concurrent_per_repo", 1, "test")
        other = self.two_idea_goal()
        store, scope, project = self.jobs.store, self.scope, self.project
        store.accept(scope, project, job_id='old-active-plan', kind='plan_queued_idea',
                     request={'idea_id': other, 'engine': 'claude'})
        for number in range(55):
            job_id = f'newer-terminal-{number:02d}'
            store.accept(scope, project, job_id=job_id, kind='reply', request={'fixture': number})
            claimed = store.claim(scope, project, job_id, expected_version=0)
            store.finish(scope, project, job_id, claimed['token'], result={'fixture': number})
        self.assertNotIn('old-active-plan', [job['job_id'] for job in self.jobs.snapshot()])

        summary = self.tick()

        self.assertEqual(summary["actions"], [])
        self.assertIn("capacity_full", [row["reason"] for row in summary["skipped"]])
        self.assertEqual(self.plans(), [])

    def terminal_jobs(self, size, *, prefix='history'):
        """Finished jobs for this fixture's own Idea association."""
        store, scope, project = self.jobs.store, self.scope, self.project
        for number in range(size):
            job_id = f'{prefix}-{number:04d}'
            store.accept(scope, project, job_id=job_id, kind='new_idea',
                         request={'idea_id': self.idea, 'fixture': number})
            claimed = store.claim(scope, project, job_id, expected_version=0)
            store.finish(scope, project, job_id, claimed['token'], result={'fixture': number})

    def grow_history(self, size):
        """Unrelated Missions, claims and goal facts, and finished jobs for the
        goal's own Idea, none of which the guard may read in full."""
        from agentos.ids import ulid
        self.terminal_jobs(size)
        for number in range(size):
            self.mission(ulid(), goal=f'Unrelated history {number}')
            self.brain._event(brain_progress.CLAIM_KIND, {
                'repo_root': self.brain.repo_root, 'standing_intent_id': 'old-goal',
                'step': 'fill_capacity', 'target_key': f'plan:history-{number}',
                'observed': {'idea_id': f'history-{number}'}}, None)
            self.brain._event('operator_brain.goal_lifecycle', {
                'repo_root': self.brain.repo_root, 'goal_id': f'old-goal-{number}',
                'action': 'pause'}, None)

    def test_work_under_the_lock_does_not_grow_with_history(self):
        from tests.test_statement_counts_native import counted
        counts = {}
        for size in (10, 200):
            if size != 10:
                self.setUp()
            self.grow_history(size)
            self.grant()
            measured = []
            claim, guard = brain_progress._Pass.claim, brain_progress._Pass.guard_effect

            def measure(name, real):
                def call(pass_, *args, **kwargs):
                    with counted() as counter:
                        started = time.monotonic()
                        result = real(pass_, *args, **kwargs)
                    measured.append((name, len(counter.statements),
                                     round((time.monotonic() - started) * 1000, 1)))
                    return result
                return call
            with mock.patch.object(brain_progress._Pass, "claim", measure("claim", claim)), \
                    mock.patch.object(brain_progress._Pass, "guard_effect",
                                      measure("accept", guard)):
                summary = self.tick()
            self.assertEqual([row["effect_bound"] for row in summary["actions"]], [True], summary)
            counts[size] = measured
            for job in self.plans():
                self.settle(job["job_id"])
        print(f"\nin-lock statements and milliseconds: {counts}")
        self.assertEqual([(name, statements) for name, statements, _ in counts[10]],
                         [(name, statements) for name, statements, _ in counts[200]])
        self.assertTrue(all(statements <= 40 for _, statements, _ in counts[200]), counts)

    def test_job_finishing_between_scope_and_count_still_holds_its_slot(self):
        from agentos.ids import ulid
        set_value("admission.max_concurrent_per_repo", 1, "test")
        other = self.two_idea_goal()
        store, scope, project = self.jobs.store, self.scope, self.project
        store.accept(scope, project, job_id='other-plan', kind='plan_queued_idea',
                     request={'idea_id': other, 'engine': 'claude'})
        running = store.claim(scope, project, 'other-plan', expected_version=0)
        real_scope, finished = brain_progress._Pass.capacity_scope, []

        def scope_then_finish(pass_):
            scope_ids = real_scope(pass_)
            if not finished:
                # The job publishes its Mission after the scope was read.
                store.finish(scope, project, 'other-plan', running['token'],
                             result={'state': 'SPEC_READY'})
                finished.append(self.mission(ulid(), goal='Published by the finished job'))
            return scope_ids
        with mock.patch.object(brain_progress._Pass, "capacity_scope", scope_then_finish):
            summary = self.tick()

        self.assertTrue(finished)
        self.assertEqual(summary["actions"], [])
        self.assertIn("capacity_full", [row["reason"] for row in summary["skipped"]])
        self.assertEqual([job["job_id"] for job in self.plans()], ['other-plan'])

    def test_job_accepted_and_finished_after_observation_refuses_then_counts(self):
        from agentos.ids import ulid
        set_value("admission.max_concurrent_per_repo", 1, "test")
        other = self.two_idea_goal()
        store, scope, project = self.jobs.store, self.scope, self.project
        goal = self.brain._active_intent_node()
        real_claim, happened = brain_progress._Pass.claim, []

        def claim_then_another_plan_finishes(pass_, candidate, evidence):
            result = real_claim(pass_, candidate, evidence)
            if happened:
                return result
            happened.append(candidate.target_key)
            # A model turn plans the other goal Idea; its job is accepted and
            # finishes, publishing a Mission, all before this acceptance.
            with self.database.transaction(scope) as conn:  # No launcher can claim it first.
                store.accept_locked(conn, scope, project, job_id='late-plan',
                                    kind='plan_queued_idea',
                                    request={'idea_id': other, 'engine': 'claude'})
                running = store.claim_locked(conn, scope, project, job_id='late-plan',
                                             expected_version=0)
            mission = self.mission(ulid(), goal='Published by the late plan',
                                   payload={'repository': {'root': str(self.repo)}})
            store.finish(scope, project, 'late-plan', running['token'],
                         result={'state': 'SPEC_READY', 'mission_id': mission.id})
            self.brain._event('operator_brain.action', {
                'repo_root': self.brain.repo_root, 'action': 'plan_queued',
                'status': 'success', 'standing_intent_id': goal.id,
                'target': {'idea_id': other, 'engine': 'claude'},
                'result': {'mission_id': mission.id}}, goal.id)
            return result
        with mock.patch.object(brain_progress._Pass, "claim", claim_then_another_plan_finishes):
            summary = self.tick()

        self.assertEqual([row.get("refusal") for row in summary["actions"]],
                         ["planning_finished_after_observation"], summary)
        self.assertEqual([job["job_id"] for job in self.plans()], ['late-plan'])
        self.assertEqual(self.released(), ["planning_finished_after_observation"])

        self.later(brain_progress.REFUSAL_BACKOFF_SECONDS + 1)
        later = self.tick()

        self.assertEqual(later["actions"], [])
        self.assertIn("capacity_full", [row["reason"] for row in later["skipped"]])
        self.assertEqual([job["job_id"] for job in self.plans()], ['late-plan'])

    def unknown_outcome_job(self):
        """A real planning job for this fixture's Idea whose worker outcome is
        unknown: the fixture routes no automatic engine, so its worker is lost."""
        job_id = self.jobs.submit(kind='plan_queued_idea',
                                  request={'idea_id': self.idea, 'engine': 'claude'})
        self.assertTrue(self.settle(job_id)["reconciliation_required"])
        return job_id

    def assert_reconciled_from_storage(self, job_id):
        self.assertNotIn(job_id, [job['job_id'] for job in self.jobs.snapshot()])
        summary = self.tick()
        self.assertEqual([(row["step"], row["status"]) for row in summary["actions"]],
                         [("reconcile_planning", "acted")], summary)
        self.assertFalse(self.jobs.get(job_id)["reconciliation_required"])

    def test_unknown_outcome_behind_newer_finished_jobs_is_reconciled(self):
        self.grant()
        job_id = self.unknown_outcome_job()
        self.terminal_jobs(55, prefix='newer')
        self.assert_reconciled_from_storage(job_id)

    def test_unknown_outcome_older_than_a_day_is_reconciled(self):
        self.grant()
        job_id = self.unknown_outcome_job()
        self.admin.execute("UPDATE agentos.job_attempts SET finished_at=finished_at-interval '2 days', "
                           "started_at=started_at-interval '2 days' WHERE job_id=%s", (job_id,))
        self.assert_reconciled_from_storage(job_id)

    def plan_rows_visited(self, sql, params):
        """Job and attempt rows the plan read or filtered, from EXPLAIN ANALYZE.

        Row-level security subplans on the identity tables are not counted:
        they are the same for every query and grow only with other tests.
        """
        from agentos.storage.database import require_project

        def visited(node):
            own = ((node.get("Actual Rows", 0) * node.get("Actual Loops", 1)
                    + node.get("Rows Removed by Filter", 0)
                    + node.get("Rows Removed by Index Recheck", 0))
                   if node.get("Relation Name") in {"jobs", "job_attempts", "journal"} else 0)
            return own + sum(visited(child) for child in node.get("Plans", []))
        with self.graph.database.read_snapshot(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            plan = conn.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql,
                                params).fetchone()
        root = list(plan.values())[0][0]["Plan"]

        def scans(node):
            here = ([f'{node["Node Type"]} {node.get("Index Name") or node["Relation Name"]}']
                    if node.get("Relation Name") in {"jobs", "job_attempts", "journal"} else [])
            return here + [scan for child in node.get("Plans", []) for scan in scans(child)]
        return visited(root), scans(root)

    def test_capacity_queries_visit_rows_bounded_by_live_work(self):
        from agentos.storage import effect_guard as guard
        from datetime import datetime, timezone
        report = {}
        # Both sizes are past where a sequential scan wins. On a table of a
        # few pages it can: with cheaper access policies, 20 and even 200
        # terminal jobs read every attempt. The core holds about 4,500
        # attempts (2026-11-27).
        for size in (400, 800):
            if size != 400:
                self.setUp()
            self.terminal_jobs(size)
            self.jobs.store.accept(self.scope, self.project, job_id='live-plan',
                                   kind='plan_queued_idea',
                                   request={'idea_id': self.idea, 'engine': 'claude'})
            # Production tables have statistics; a fresh fixture must collect them.
            self.admin.execute('ANALYZE agentos.jobs, agentos.job_attempts')
            ws, project, ideas = self.scope.workspace, self.project, [self.idea]
            live = ['queued', 'running']
            report[size] = {
                "live_jobs": self.plan_rows_visited(guard.LIVE_JOBS_SQL, (ws, project, live)),
                "occupancy_jobs": self.plan_rows_visited(guard.OCCUPANCY_JOBS_SQL, (
                    ws, project, live, ideas, ws, project, ['live-plan'], ideas)),
                "accepted_job": self.plan_rows_visited(guard.ACCEPTED_JOB_SQL, (
                    ws, project, live, 'idea', self.idea, 'plan_queued_idea',
                    datetime(2000, 1, 1, tzinfo=timezone.utc))),
                "finished_after": self.plan_rows_visited(guard.JOBS_FINISHED_AFTER_SQL, (
                    sorted(brain_progress.PLANNING_JOB_KINDS), ws, project,
                    guard.live_jobs(self.graph, job_statuses=live)[1], ['job.finished', 'job.reconciled'])),
                "unknown_outcomes": self.plan_rows_visited(guard.UNKNOWN_OUTCOME_JOBS_SQL, (
                    ws, project, ideas, sorted(brain_progress.PLANNING_JOB_KINDS),
                    'worker_outcome_unknown', 50)),
            }
        print(f"\nrows visited (rows, root node) by same-Idea job history: {report}")
        for query in ("live_jobs", "occupancy_jobs", "accepted_job", "finished_after",
                      "unknown_outcomes"):
            self.assertEqual(report[400][query][0], report[800][query][0], (query, report))

    def test_last_slot_taken_between_observation_and_acceptance(self):
        set_value("admission.max_concurrent_per_repo", 1, "test")
        other = self.two_idea_goal()

        submit = self.jobs.submit

        def another_actor_plans():
            # The owner plans the other goal Idea from another thread.
            worker = threading.Thread(target=lambda: submit(
                kind='plan_queued_idea', launch=False,
                request={'idea_id': other, 'engine': 'claude'}))
            worker.start()
            worker.join()
        with self.before_submit(another_actor_plans):
            summary = self.tick()

        self.assertEqual([row.get("refusal") for row in summary["actions"]], ["capacity_full"])
        self.assertEqual([job["association"]["id"] for job in self.plans()], [other])
        self.assertEqual(self.payloads(brain_progress.EFFECT_KIND), [])
        self.assertEqual(self.released(), ["capacity_full"])


class AnsweredAuthorizationDriverTest(NativeGraphCase):
    """Use real turns and synchronous monitor ticks; no answer wake is sent."""

    def setUp(self):
        ProgressPassTest.setUp(self)
        self.brain.nudge("Complete this authorized work")
        self.transport.responses.extend([
            proposal("submit_idea", {"text": "Authorized work", "engine": "claude"},
                     ask_first=True),
            *[proposal() for _ in range(8)],
        ])
        self.card = self.graph.require(self.brain.step()["decision_id"])
        self.driver = BrainDriver(self.brain, interval=60.0)
        self.driver._tick(False)
        self.driver._tick(False)
        self.assertEqual(self.brain.continuation()["status"], "settled")
        self.assertEqual(self.actions(), [])
        self.assertEqual(self.service.calls, [])

    def answer(self, choice="authorize", channel="browser"):
        from agentos.brain_trust import record_decision_answer
        return record_decision_answer(self.graph, self.card, choice, "brian", channel)

    def actions(self):
        return [node for node in events(self.graph, "operator_brain.action")
                if node.payload.get("authorization_id") == self.card.id]

    def assert_executed_once(self):
        actions = self.actions()
        self.assertEqual(len(actions), 1, actions)
        self.assertEqual(actions[0].payload["status"], "success")
        self.assertEqual(self.service.calls, [("submit_idea", "Authorized work", "claude")])

    def drain_ticks_and_wakes(self):
        for _ in range(3):
            self.driver._tick(False)
        for _ in range(2):
            self.driver.wake_up()
            self.driver._tick(self.driver._wait_for_wake())

    def test_monitor_executes_owner_answer_without_wake_or_new_brain_message(self):
        requests = list(self.graph.nodes_of_type("Conversation", limit=100))
        model_calls = len(self.transport.calls)
        before = self.driver._last_digest
        self.answer()
        state, _ = self.brain.sense()
        self.assertEqual(state["answered_authorization_ids"], [self.card.id])
        self.assertNotEqual(self.brain.progress_digest(state), before)
        with mock.patch.object(self.driver, '_record', wraps=self.driver._record) as records:
            self.driver._tick(False)
        turn = next(call.args[0] for call in records.call_args_list
                    if 'judgment' in call.args[0])
        self.assertIn("answered_authorization_ids:owner_authorized",
                      turn["judgment"]["reasons"])
        self.assert_executed_once()
        self.assertEqual(len(self.transport.calls), model_calls)
        self.assertEqual(self.brain.sense()[0]["answered_authorization_ids"], [])
        # Duplicate delivery through the existing settlement path is also inert.
        self.brain._resume_authorization(self.card)
        self.drain_ticks_and_wakes()
        self.assert_executed_once()
        self.assertEqual(self.graph.nodes_of_type("Conversation", limit=100), requests)

    def test_restart_from_checkpoint_before_answer_and_duplicate_relay_wakes(self):
        from agentos.brain_driver import prepare_operator_driver
        checkpoint = self.brain.continuation()
        self.answer()
        self.brain = OperatorBrain(self.service, self.repo, jobs=self.jobs)
        self.driver = BrainDriver(self.brain, interval=60.0)
        self.assertTrue(prepare_operator_driver(self.brain, self.driver))
        self.assertEqual(self.driver._last_digest, checkpoint["to_progress_digest"])
        self.driver.wake_up()  # Startup wake.
        self.driver.wake_up()  # Relayed browser wake, coalesced with startup.
        self.driver._tick(self.driver._wait_for_wake())
        self.assert_executed_once()
        self.drain_ticks_and_wakes()
        self.assert_executed_once()
        # Restart again after settlement, then deliver the old wake once more.
        self.brain = OperatorBrain(self.service, self.repo, jobs=self.jobs)
        self.driver = BrainDriver(self.brain, interval=60.0)
        prepare_operator_driver(self.brain, self.driver)
        self.driver.wake_up()
        self.driver._tick(self.driver._wait_for_wake())
        self.assert_executed_once()

    def test_rejected_withdrawn_and_non_owner_answers_never_execute(self):
        for choice, channel in (("reject", "browser"), ("withdrawn", "browser"),
                                ("authorize", None)):
            with self.subTest(choice=choice, channel=channel):
                self.setUp()
                if channel is None:
                    # Since 3847a8fd an answer without an owner channel is
                    # refused when it is recorded, not only at execution.
                    from agentos.brain_trust import MissionGradeError
                    with self.assertRaisesRegex(MissionGradeError, "decision.owner_channel_required"):
                        self.answer(choice, channel)
                else:
                    self.answer(choice, channel)
                self.drain_ticks_and_wakes()
                self.assertFalse(any(node.payload.get("status") == "success"
                                     for node in self.actions()))
                self.assertEqual(self.service.calls, [])

    def test_answer_cannot_execute_after_goal_is_paused_or_replaced(self):
        for command in ("/pause", "replacement"):
            with self.subTest(command=command):
                self.setUp()
                self.answer()
                if command == "/pause":
                    self.brain.conversational_intent(command)
                else:
                    self.brain.nudge("A replacement goal")
                self.assertEqual(self.brain.sense()[0]["answered_authorization_ids"], [])
                self.drain_ticks_and_wakes()
                self.assertEqual(self.actions(), [])
                self.assertEqual(self.service.calls, [])


class DriverJudgmentTest(ProgressPassTest):
    """The driver runs a model turn only when a state change needs judgment.

    The real Operator Brain senses a disposable native graph and runs the real
    progress pass. Only the model turn is replaced, so the test can count it.
    """

    def setUp(self):
        super().setUp()
        set_value("admission.max_concurrent_per_repo", 1, "test")
        self.idea_node = self.idea("Queued goal work")
        self.running = self.mission("Build already in flight")
        self.board({"mission_id": self.running.id, "state": "RUNNING"})
        self.assigned(self.idea_node, self.running)
        self.turns = []

        def model_turn(*, observed_progress):
            self.turns.append(observed_progress)
            return {"status": "idle", "report": "model turn",
                    "progress": {"after": observed_progress}}
        self.enterContext(mock.patch.object(self.brain, "run_progress_turn",
                                            side_effect=model_turn))
        self.driver = BrainDriver(self.brain, interval=60.0)
        # The first observation always goes to the model; the next unchanged
        # tick keeps its facts for comparing the next change.
        self.driver._tick(False)
        self.driver._tick(False)
        self.assertEqual(len(self.turns), 1)

    def move(self, state):
        self.move_first(state)

    def test_each_tick_reconciles_this_process_run_leases_and_survives_failure(self):
        # Runs this process launched keep their Fly lease here; the worker
        # cannot release it (fly-claude stayed locked, 2026-10-30).
        with mock.patch("agentos.runner.fly_exec.reconcile_run_leases") as reconcile:
            self.driver._tick(False)
        reconcile.assert_called_once_with(self.brain.service)
        with mock.patch("agentos.runner.fly_exec.reconcile_run_leases",
                        side_effect=RuntimeError("fly api down")):
            self.move("VERIFYING")
            self.driver._tick(False)
        self.assertEqual(self.driver.last()["status"], "idle")

    def test_routine_change_renders_status_without_a_model_turn(self):
        self.move("VERIFYING")
        self.driver._tick(False)

        self.assertEqual(len(self.turns), 1)
        last = self.driver.last()
        self.assertEqual(last["judgment"], {"model_turn": False, "reasons": []})
        self.assertEqual(last["status"], "idle")
        brief = last["status_brief"]
        self.assertEqual(last["report"], brief["report"])
        self.assertEqual(brief["result"], {"pass": "idle", "acted": []})
        self.assertEqual(brief["stage"]["missions"], {"VERIFYING": 1})
        self.assertIsNone(brief["blocker"])
        self.assertEqual(brief["next_action"],
                         {"code": "wait_for_capacity", "target": self.idea_node.id})
        self.assertRegex(brief["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIn("Builds: 1 verifying.", brief["report"])
        self.assertIn("Nothing is blocked.", brief["report"])
        checkpoint = self.brain.continuation()
        self.assertEqual((checkpoint["status"], checkpoint["reason"]),
                         ("settled", "routine_state_change"))
        self.assertEqual(checkpoint["to_progress_digest"], brief["progress_digest"])
        # The settled checkpoint means a restart needs no catch-up model turn.
        from agentos.brain_driver import prepare_operator_driver
        self.assertFalse(prepare_operator_driver(self.brain, BrainDriver(self.brain, interval=60.0)))

        self.move("REVIEWING")
        self.driver._tick(False)
        self.driver._tick(False)
        self.assertEqual(len(self.turns), 1)
        self.assertEqual(self.driver.last()["status_brief"]["stage"]["missions"],
                         {"REVIEWING": 1})

    def test_the_pass_planning_by_itself_needs_no_model_turn(self):
        # A freed slot: the pass plans the next goal Idea and nothing else moves.
        set_value("admission.max_concurrent_per_repo", 2, "test")
        self.driver._tick(False)

        self.assertEqual(self.planned(), [self.idea_node.id])
        self.assertEqual(len(self.turns), 1)
        self.assertEqual(self.driver.last()["judgment"], {"model_turn": False, "reasons": []})
        brief = self.driver.last()["status_brief"]
        self.assertEqual(brief["result"], {"pass": "acted", "acted": [f"plan:{self.idea_node.id}"]})
        self.assertEqual(brief["stage"]["live_planning_jobs"], 1)

    def test_changes_that_need_judgment_still_run_the_model(self):
        cases = (
            ("missions:mission_failed", lambda: self.move("FAILED")),
            # Leaving the board can finish the goal: acceptance needs the model.
            ("missions:mission_left_board", lambda: self.move("MERGED")),
            # A revised spec waits for an approval decision.
            ("missions:mission_spec_ready", lambda: self.move("SPEC_READY")),
            ("canonical_gate:status_failed", lambda: setattr(
                self.service, "canonical_gate", {"status": "failed", "commit": "a" * 40})),
            ("goal_or_owner_turn_changed", lambda: self.brain.nudge(
                f"Complete only {self.idea_node.id} {self.running.id} and report back")),
        )
        for reason, change in cases:
            with self.subTest(reason=reason):
                self.setUp()
                change()
                self.driver._tick(False)
                self.assertEqual(len(self.turns), 2)
                judgment = self.driver.last()["judgment"]
                self.assertTrue(judgment["model_turn"])
                self.assertIn(reason, judgment["reasons"])

    def revoke(self):
        decision = next(node for node in self.graph.nodes_of_type("Decision", limit=100)
                        if node.payload.get("kind") == "operator_brain.goal_delegation")
        answer = self.graph.put_node("Answer", {"choice": "reject", "approver": "brian"},
                                     {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(answer.id, decision.id, "answers")

    def expire(self):
        """The trust gate's view of a lapsed grant: it no longer authorizes."""
        real = self.brain._trust_provenance

        def lapsed(*args, **kwargs):
            classification, trust = real(*args, **kwargs)
            trust = {**trust, "authorization_mode": "ask_first"}
            trust.pop("goal_delegation", None)
            return classification, trust
        self.enterContext(mock.patch.object(self.brain, "_trust_provenance", side_effect=lapsed))

    def test_revoked_or_expired_grants_still_stop_the_pass(self):
        for name, lose_grant in (("revoked", self.revoke), ("expired", self.expire)):
            with self.subTest(grant=name):
                self.setUp()
                lose_grant()
                set_value("admission.max_concurrent_per_repo", 2, "test")
                self.move("VERIFYING")  # routine by itself
                self.driver._tick(False)

                self.assertEqual(self.planned(), [])
                self.assertEqual(self.payloads(brain_progress.CLAIM_KIND), [])
                self.assertEqual([row["target_key"] for row in self.skips("authorization_required")],
                                 [f"plan:{self.idea_node.id}"])
                # The block goes to the model, which asks the owner; code never
                # settles it.
                self.assertEqual(len(self.turns), 2)
                self.assertIn("pass:authorization_required",
                              self.driver.last()["judgment"]["reasons"])
                brief = self.driver.last()["status_brief"]
                self.assertEqual(brief["blocker"], {"code": "authorization_required",
                                                    "target": f"plan:{self.idea_node.id}"})
                self.assertEqual(brief["next_action"]["code"], "owner_answer")

    def test_a_paused_brain_or_goal_is_never_settled_in_code(self):
        for name, stop in (("brain", self.pause_brain), ("goal", self.pause_goal)):
            with self.subTest(stopped=name):
                self.setUp()
                stop()
                set_value("admission.max_concurrent_per_repo", 2, "test")
                self.move("VERIFYING")
                self.driver._tick(False)
                self.assertEqual(self.planned(), [])
                self.assertEqual(len(self.turns), 2)
                self.assertTrue(self.driver.last()["judgment"]["reasons"][0].startswith("pass_"))
                checkpoint = self.brain.continuation()
                self.assertNotEqual((checkpoint or {}).get("reason"), "routine_state_change")


class JudgmentRulesTest(unittest.TestCase):
    def test_delivery_stages_do_not_disappear_into_wait_for_change(self):
        for state, expected in (({'missions': [{'mission_id': 'm', 'state': 'DRAFT_READY'}]}, 'wait_for_merge'),
                                ({'recent_history': [{'mission_id': 'm', 'state': 'MERGED'}]}, 'verify_deployment')):
            brief = brain_progress.status_brief(state, {}, digest=None, at='now')
            self.assertEqual(brief['next_action'], {'code': expected, 'target': 'm'})
            self.assertIsNone(brief['blocker'])

    def test_status_does_not_call_a_retrospective_card_a_blocker(self):
        card = {'decision_id': 'ratify', 'kind': 'operator_brain.trust_ratification'}
        brief = brain_progress.status_brief({'open_decisions': [card]}, {}, digest=None, at='now')
        self.assertIsNone(brief['blocker'])
        required = {'decision_id': 'owner', 'kind': 'unknown'}
        brief = brain_progress.status_brief({'open_decisions': [card, required]}, {}, digest=None, at='now')
        self.assertEqual(brief['blocker'], {'code': 'owner_decision_open', 'target': 'owner'})

    """The pure rules: which job and board changes code may settle."""

    brain = SimpleNamespace(pending_continuation=lambda: None)
    idle = {"status": "idle", "actions": [], "skipped": []}

    def reasons(self, key, old, new, summary=None, brain=None):
        before, after = {"control": "c", key: old}, {"control": "c", key: new}
        return brain_progress.judgment_reasons(brain or self.brain, before, after,
                                               summary or self.idle)

    def job(self, status, **extra):
        return [{"job_id": "j1", "kind": "plan_queued_idea", "status": status, **extra}]

    def test_only_new_answered_authorization_ids_need_judgment(self):
        key = "answered_authorization_ids"
        for old, new in ((None, []), (["a"], []), (["a", "b"], ["b", "a"]),
                         (["a", "b"], ["b"])):
            self.assertEqual(self.reasons(key, old, new), [])
        for old, new in ((None, ["a"]), ([], ["a"]), (["a"], ["a", "b"]),
                         (["a"], ["b"])):
            self.assertEqual(self.reasons(key, old, new), [key + ":owner_authorized"])

    def test_planning_failures_code_already_handles_are_routine(self):
        unknown = {"code": brain_progress.UNKNOWN_OUTCOME}
        transient = {"code": "fly_exec.api_failed"}
        self.assertEqual(self.reasons("planning_jobs", None, self.job("running")), [])
        self.assertEqual(self.reasons("planning_jobs", self.job("running"),
                                      self.job("error", error=unknown)), [])
        self.assertEqual(self.reasons("planning_jobs", self.job("running"),
                                      self.job("error", error=transient, attempt=1)), [])
        self.assertEqual(self.reasons("planning_jobs", self.job("running"), []), [])
        self.assertEqual(self.reasons("planning_jobs", self.job("running"),
                                      self.job("error", error=transient, attempt=3)),
                         ["planning_jobs:job_error"])
        self.assertEqual(self.reasons("planning_jobs", self.job("running"),
                                      self.job("error", error={"code": "planner.refused"})),
                         ["planning_jobs:job_error"])
        self.assertEqual(self.reasons("landing_jobs", self.job("running"),
                                      self.job("done")), ["landing_jobs:job_done"])

    def test_missions_move_routinely_only_between_pipeline_stages(self):
        running = [{"mission_id": "m1", "state": "RUNNING", "version": "v1"}]
        reviewing = [{"mission_id": "m1", "state": "REVIEWING", "version": "v2"}]
        added = running + [{"mission_id": "m2", "state": "SPEC_READY"}]
        self.assertEqual(self.reasons("missions", running, reviewing), [])
        self.assertEqual(self.reasons("missions", running, added), ["missions:mission_added"])
        self.assertEqual(self.reasons("missions", running, []), ["missions:mission_left_board"])
        self.assertEqual(self.reasons("missions", running, [{**running[0], "state": "FAILED"}]),
                         ["missions:mission_failed"])

    def test_targets_deploy_and_unknown_facts(self):
        queued = [{"id": "i1", "type": "Idea", "status": "queued", "label": "x"}]
        planning = [{"id": "i2", "type": "Idea", "status": "planning", "label": "x"}]
        done = [{"id": "i3", "type": "Idea", "status": "done", "label": "x"}]
        self.assertEqual(self.reasons("assignment_targets", queued, planning), [])
        self.assertEqual(self.reasons("assignment_targets", planning, done),
                         ["assignment_targets:target_done"])
        self.assertEqual(self.reasons("deploy", {"status": "attested"},
                                      {"status": "attested", "deployed_commit": "b" * 40}), [])
        self.assertEqual(self.reasons("deploy", {"status": "attested"},
                                      {"status": "candidate_failed"}),
                         ["deploy:status_candidate_failed"])
        self.assertEqual(self.reasons("queued_idea_depth", 2, 1), [])
        self.assertEqual(self.reasons("open_decisions", [], [{"decision_id": "d"}]),
                         ["open_decisions:changed"])
        self.assertEqual(self.reasons("maintenance_grants", [], [{"decision_id": "g"}]),
                         ["maintenance_grants:changed"])

    def test_pending_continuation_and_pass_blocks_need_judgment(self):
        pending = SimpleNamespace(pending_continuation=lambda: {"status": "pending"})
        self.assertEqual(self.reasons("queued_idea_depth", 1, 1, brain=pending),
                         ["continuation_pending"])
        blocked = {"status": "idle", "skipped": [
            {"step": "fill_capacity", "target_key": "capacity", "reason": "capacity_full"},
            {"step": "fill_capacity", "target_key": "plan:i", "reason": "plan_attempts_exhausted"}],
            "actions": [{"target_key": "plan:j", "status": "failure"}]}
        self.assertEqual(self.reasons("queued_idea_depth", 1, 1, summary=blocked),
                         ["pass:plan_attempts_exhausted", "pass:effect_failure"])


class MonitorProgressNativeTest(_NativePolicy, planning_native.PlanningCapabilitiesNativeTest):
    """The real product producer feeds one durable episode without a model turn."""

    def repair_launch_fixture(self, **kwargs):
        # The borrowed fixture moves the policy store to a state root of its
        # own; that root names this native project too.
        NativeGraphCase.configure_native_state(self, self.root / "repair-policy")
        return super().repair_launch_fixture(**kwargs)

    def unavailable_probe(self):
        from agentos import system_health
        from tests.test_infra_watchdog import wd
        now = time.time()
        reading = {**self.monitor_source.payload['reading'], 'started_at': now, 'observed_at': now,
                   'status': 'unavailable', 'reason': 'deployment_changed', 'target': None, 'finding': None}
        wd.write_status(str(self.service.state_root / 'infra-watchdog'), {},
                        {'product_readings': {'front_door': reading}}, now)
        with mock.patch.dict(os.environ, {'AGENTOS_CORE_RELEASE_REPOSITORY': 'btmerr/fixture'}):
            system_health.retain_product_readings(self.service, now=now)

    def test_absent_unavailable_and_stale_observation_do_not_page_or_request_reasoning(self):
        from agentos import brain_delegation, system_health
        self.goal = self.brain.nudge('Repair the front door.\n## Budget\nderived_ideas 1\n'
            '## Derivation paths\nweb/index.html\n## Repair monitors\nfront_door')
        goal = self.graph.require(self.goal['id'])
        absent = brain_progress.repair_progress(brain_progress.repair_observation(self.brain, goal))
        brain_progress._retain_repair_episode(self.brain, goal)
        self.assertIsNone(absent['blocker'])
        self.assertIsNone(brain_progress._repair_change(None, absent))
        self.monitor_fixture()
        self.goal = self.brain.nudge(self.graph.require(self.goal['id']).payload['statement']
                                    + '\n## Context\nA fresh selected Goal awaiting its grant.')
        goal = self.graph.require(self.goal['id'])
        brain_delegation.create_decision(self.graph, goal=goal, idea_ids=[self.idea], repo_root=self.brain.repo_root,
            repository_identity=self.brain._repository_identity(), brain_epoch=2, actor=self.brain.actor)
        unanswered = brain_progress.repair_progress(brain_progress.repair_observation(self.brain, goal))
        brain_progress._retain_repair_episode(self.brain, goal)
        self.assertIsNone(unanswered['blocker'])
        self.assertIsNone(brain_progress._repair_change(absent, unanswered))
        self.unavailable_probe()
        for delay in (0, 600):
            with mock.patch.object(system_health.time, 'time', return_value=time.time() + delay):
                current = brain_progress.repair_progress(brain_progress.repair_observation(self.brain, goal))
                brain_progress._retain_repair_episode(self.brain, goal)
            self.assertIsNone(current['blocker'])
            self.assertIsNone(brain_progress._repair_change(absent, current))
        self.assertEqual(system_health.cards(self.graph, system_health.OPERATOR_ATTENTION), [])
        self.assertEqual(self.brain_provider.calls, [])

    def test_active_repair_keeps_its_stage_when_live_observation_is_unavailable(self):
        from agentos import system_health
        fixture = self.repair_launch_fixture(planned=True, approve=False)
        goal = fixture['goal']
        before_state, _ = self.brain.sense()
        before = brain_progress.repair_progress(brain_progress.repair_observation(self.brain, goal))
        self.assertEqual(before['stage'], 'planning')
        self.unavailable_probe()
        for delay in (0, 600):
            with mock.patch.object(system_health.time, 'time', return_value=time.time() + delay):
                after = brain_progress.repair_progress(brain_progress.repair_observation(self.brain, goal))
                brain_progress._retain_repair_episode(self.brain, goal)
                state, world = self.brain.sense()
                run = brain_progress._Pass(self.brain, goal, state, world)
                self.assertEqual(list(run.repair_candidates()), [])
                self.assertEqual([row['reason'] for row in run.skipped], ['waiting_product_observation'])
                self.assertEqual(brain_progress.judgment_reasons(self.brain,
                    brain_progress.progress_facts(self.brain, before_state), brain_progress.progress_facts(self.brain, state),
                    {'status': 'idle', 'skipped': run.skipped}), [])
            self.assertEqual(before, after)
        self.assertEqual(system_health.cards(self.graph, system_health.OPERATOR_ATTENTION), [])

    def test_empty_diagnosing_batch_is_a_visible_blocker(self):
        self.monitor_fixture()
        goal = self.graph.require(self.goal['id'])
        brain_progress._retain_repair_episode(self.brain, goal)
        _, world = self.brain.sense()
        self.brain_provider.responses.append({'world_digest': world, 'mission_actions': [], 'actions': []})
        self.assertEqual(self.brain.step()['status'], 'idle')
        self.assertEqual(brain_progress.repair_observation(self.brain, goal)['blocker'], 'diagnosis_returned_no_repair')

    def test_failed_diagnosing_submission_is_a_visible_blocker(self):
        from agentos.errors import ServiceError
        self.monitor_fixture()
        goal = self.graph.require(self.goal['id'])
        brain_progress._retain_repair_episode(self.brain, goal)
        observed = brain_progress.repair_observation(self.brain, goal)
        _, world = self.brain.sense()
        target = {'text': 'Fix the JavaScript reference\n## Evidence\n' + observed['evidence_id']
                  + '\n## Writable paths\nweb/index.html', 'evidence_id': observed['evidence_id'], 'engine': 'stub'}
        self.brain_provider.responses.append({'world_digest': world, 'mission_actions': [],
            'actions': [planning_native.proposal('submit_idea', target)]})
        with mock.patch.object(self.service, 'queue_idea', side_effect=ServiceError('fixture.queue_refused')):
            self.assertEqual(self.brain.step()['status'], 'failure')
        self.assertEqual(brain_progress.repair_observation(self.brain, goal)['blocker'], 'diagnosis_returned_no_repair')

    def test_malformed_mission_lineage_blocks_only_that_repair(self):
        fixture = self.repair_launch_fixture(planned=True, reserve=False)
        mission = fixture['mission']
        self.graph.put_edge(mission.id, mission.id, 'supersedes')
        state, world = self.brain.sense()
        self.assertEqual(state['repair_progress']['blocker'], 'repair_lineage_cycle')
        run = brain_progress._Pass(self.brain, fixture['goal'], state, world)
        self.assertEqual(list(run.repair_candidates()), [])
        run.resume_approved_repairs()
        self.assertTrue(run.skipped)
        brain_progress.judgment_reasons(self.brain, {}, brain_progress.progress_facts(self.brain, state),
                                       {'status': 'idle', 'skipped': run.skipped})
        self.assertEqual(self.brain_provider.calls, [])

    def test_sensing_is_pure_and_concurrent_observers_reuse_one_episode(self):
        from concurrent.futures import ThreadPoolExecutor
        from agentos import brain_delegation
        self.monitor_fixture()
        goal = self.graph.require(self.goal['id'])
        token = self.graph.mutation_token()
        before, _ = self.brain.sense()
        again, _ = self.brain.sense()
        self.assertEqual(self.graph.mutation_token(), token)
        self.assertEqual(before['repair_progress'], again['repair_progress'])
        self.assertEqual(before['repair_progress']['stage'], 'observed')
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: brain_progress._retain_repair_episode(self.brain, goal), range(2)))
        retained = self.graph.events_matching(kind='operator_brain.monitor_episode', limit=10)
        self.assertEqual(len(retained), 1)
        evidence = retained[0]
        self.assertIsNotNone(brain_delegation._goal_evidence(self.graph, goal=goal,
            evidence_id=evidence.id, brain_epoch=2, actor=self.brain.actor))
        state, _ = self.brain.sense()
        self.assertEqual(state['repair_progress']['stage'], 'diagnosing')
        self.assertEqual(state['repair_progress']['evidence_id'], evidence.id)
        self.assertIn(evidence.id, [row['id'] for row in state['derivable_evidence']])
        brain_progress._retain_repair_episode(self.brain, goal)
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.monitor_episode', limit=10)), 1)
        self.assertEqual(self.brain_provider.calls, [])
        self.assertEqual(self.planner.calls, [])

    def test_probe_refresh_and_brain_restart_keep_episode_and_semantic_progress(self):
        from copy import deepcopy
        from agentos import system_health
        from tests.test_infra_watchdog import wd
        source = self.monitor_fixture()
        goal = self.graph.require(self.goal['id'])
        brain_progress._retain_repair_episode(self.brain, goal)
        original = brain_progress.repair_progress(brain_progress.repair_observation(self.brain, goal))
        later = source.payload['reading']['observed_at'] + 30
        reading = deepcopy(source.payload['reading'])
        reading.update(started_at=later, observed_at=later)
        reading['target']['instance_id'] = 'restarted-serve'
        directory = self.service.state_root / 'infra-watchdog'
        wd.write_status(str(directory), {}, {'product_readings': {'front_door': reading}}, later)
        with mock.patch.dict(os.environ, {'AGENTOS_CORE_RELEASE_REPOSITORY': 'btmerr/fixture'}), \
                mock.patch('agentos.system_health.time.time', return_value=later):
            system_health.retain_product_readings(self.service, now=later)
            restarted = OperatorBrain(self.service, self.repo, transport='brain-fixture', jobs=self.jobs)
            self.assertEqual(brain_progress.repair_progress(
                brain_progress.repair_observation(restarted, goal)), original)
            brain_progress._retain_repair_episode(restarted, goal)
        self.assertEqual(len(self.graph.events_matching(kind='operator_brain.monitor_episode', limit=10)), 1)
        self.assertEqual(self.brain_provider.calls, [])

    def test_paused_goal_cannot_allocate_an_episode(self):
        self.monitor_fixture()
        goal = self.graph.require(self.goal['id'])
        self.brain.conversational_intent('/pause')
        brain_progress._retain_repair_episode(self.brain, goal)
        self.assertEqual(self.graph.events_matching(kind='operator_brain.monitor_episode', limit=10), [])

    def test_accepted_repair_plan_is_approved_without_a_brain_model_turn(self):
        fixture = self.repair_launch_fixture(planned=True, approve=False)
        planning_calls = len(self.planner.calls)
        self.assertEqual(planning_calls, 1)
        mission = fixture['mission']
        self.assertTrue(self.service.show(mission.id)['spec_readiness']['ready'],
                        self.service.show(mission.id)['spec_readiness'])
        self.brain._record_goal_target(fixture['goal'].id, mission.id, reason='fixture accepted plan')
        self.brain_provider.responses.clear()
        state, world = self.brain.sense()
        path = release_hold()
        held = brain_progress.run_pass(self.brain, state, world)
        self.assertEqual(self.service._mission_row(mission.id)['state'], 'SPEC_READY', held)
        self.assertIn('repair_candidates', self.skipped('release_drain'))
        path.unlink()
        run = brain_progress._Pass(self.brain, fixture['goal'], state, world)
        candidates = list(run.repair_candidates())
        self.assertEqual([row.proposal['action'] for row in candidates], ['approve'])
        _, trust = self.brain._trust_provenance(candidates[0].proposal,
            observed_world_digest=world, prefer_grant=True)
        self.assertEqual(trust['authorization_mode'], 'goal_delegated', trust)
        self.assertEqual(run.consider(candidates[0]), 'acted', run.skipped + run.actions)
        self.assertEqual(self.service._mission_row(mission.id)['state'], 'APPROVED')
        after, _ = self.brain.sense()
        self.assertEqual(self.brain_provider.calls, [])
        self.assertEqual(len(self.planner.calls), planning_calls)
        self.assertEqual(brain_progress.judgment_reasons(self.brain,
            brain_progress.progress_facts(self.brain, state), brain_progress.progress_facts(self.brain, after),
            {'status': 'acted', 'actions': run.actions, 'skipped': run.skipped}), [])

    def test_unsupported_diagnosis_pages_once_and_does_not_remain_in_progress(self):
        self.monitor_fixture()
        goal = self.graph.require(self.goal['id'])
        brain_progress._retain_repair_episode(self.brain, goal)
        _, world = self.brain.sense()
        self.brain_provider.responses.append({'world_digest': world, 'mission_actions': [], 'actions': [
            planning_native.proposal('report_only', {'message': 'The repair requires a file outside the permitted scope.'})]})
        result = self.brain.step()
        self.assertEqual(result['status'], 'reported', result)
        state, _ = self.brain.sense()
        self.assertEqual(state['repair_progress']['blocker'], 'diagnosis_returned_no_repair')
        for _ in range(3):
            brain_progress._retain_repair_episode(self.brain, goal)
        from agentos import system_health
        cards = system_health.cards(self.graph, system_health.OPERATOR_ATTENTION)
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(self.brain_provider.calls), 1)

    def test_restart_resumes_the_approved_repair_and_launches_one_real_process(self):
        from tests.test_service_loop import StubEngine
        fixture = self.repair_launch_fixture(planned=True, reserve=False)
        adapter = StubEngine("printf '%s\\n' '<script src=\"/work.js\"></script>' > web/index.html\n"
            "git add web/index.html\ngit -c user.name=fixture -c user.email=fixture@example.test commit -qm repair")
        adapter.engine_id = 'codex'
        adapter.effective_model = lambda model: model
        adapter.effective_effort = lambda effort: effort
        self.service.engines['codex'] = adapter
        from agentos.engine_health import record_canary_event
        record_canary_event(self.graph, {'engine': 'codex', 'passed': True, 'observed_at': time.time(), 'latency_ms': 0})
        restarted = OperatorBrain(self.service, self.repo, transport='brain-fixture', jobs=self.jobs)
        state, world = restarted.sense()
        path = release_hold()
        with mock.patch.object(self.service, 'start_run', wraps=self.service.start_run) as launch:
            held = brain_progress.run_pass(restarted, state, world)
        launch.assert_not_called()
        self.assertEqual(self.service.show(fixture['mission'].id)['state'], 'APPROVED', held)
        self.assertIn('resume_approved_repairs', self.skipped('release_drain'))
        path.unlink()
        run = brain_progress._Pass(restarted, fixture['goal'], state, world)
        run.resume_approved_repairs()
        view = self.service.show(fixture['mission'].id)
        self.assertEqual(view['state'], 'RUNNING', view.get('blocked_reason'))
        handle = self.service.registry.get(view['run_id'])
        self.assertEqual(handle.wait(timeout_seconds=10)['status'], 'succeeded')
        worktree = Path(self.graph.require(view['run_id']).payload['allocation']['worktree_path'])
        self.assertIn('/work.js', (worktree / 'web/index.html').read_text())
        state, world = restarted.sense()
        brain_progress._Pass(restarted, fixture['goal'], state, world).resume_approved_repairs()
        self.assertEqual(len(self.graph.events_with_kind_prefix(kind_prefix=brain_progress.REPAIR_ADMISSION_KIND)), 1)
        self.assertEqual(self.brain_provider.calls, [])
        self.assertEqual(len(self.planner.calls), 1)


# Keep only this module's cases; the borrowed fixtures keep their own tests.
for _case, _base in ((GoalCorrectiveReplyNativeTest, CorrectiveReplyNativeTest),
                     (CorrectiveReplyNativeTest, semantic_native.BrainSemanticRecoveryNativeTest),
                     (QueuedPlanNativeTest, planning_native.PlanningCapabilitiesNativeTest),
                     (MonitorProgressNativeTest, planning_native.PlanningCapabilitiesNativeTest),
                     (DriverJudgmentTest, ProgressPassTest)):
    for _name in dir(_base):
        if _name.startswith("test_"):
            setattr(_case, _name, None)
del _case, _base, _name


class RepairLineageWalkTest(unittest.TestCase):
    """The supersession walk refuses a loop, not two paths to one Build."""

    def walk(self, edges, sources=()):
        nodes = {name: SimpleNamespace(id=name, type="Mission")
                 for pair in edges for name in pair}
        evidence = SimpleNamespace(payload={"kind": "operator_brain.monitor_episode"})
        events = {name: SimpleNamespace(id="event-" + name, payload={"target": {"evidence_id": "evidence"}})
                  for name in sources}
        graph = SimpleNamespace(
            neighbors=lambda mission_id, edge_type, direction: [
                (None, nodes[dst]) for src, dst in edges if src == mission_id],
            get=lambda node_id: evidence if node_id == "evidence" else None)
        def repair_nodes(graph, kind, **fields):
            event = events.get(fields.get("result.idea_id"))
            return [event] if event is not None else []
        with mock.patch("agentos.brain_delegation.resolve_origin_idea", side_effect=lambda g, m: m.id), \
                mock.patch("agentos.brain_delegation._idea_family_ids", side_effect=lambda g, idea: [idea]), \
                mock.patch("agentos.brain_delegation.audit_delegated_effect", return_value=True), \
                mock.patch.object(brain_progress, "_repair_nodes", side_effect=repair_nodes):
            return brain_progress._repair_source(graph, nodes["m"], actor="brain")

    def test_diamond_reads_the_shared_older_build_once(self):
        # m supersedes a and b; a also supersedes b (a cancel with superseded_by).
        source = self.walk([("m", "a"), ("m", "b"), ("a", "b")], sources=("b",))
        self.assertEqual(source[0].id, "event-b")
        self.assertIsNone(self.walk([("m", "a"), ("m", "b"), ("a", "b")]))

    def test_loop_is_still_refused(self):
        for edges in ([("m", "m")], [("m", "a"), ("a", "m")]):
            with self.assertRaises(brain_progress.EffectRefused) as raised:
                self.walk(edges)
            self.assertIn("repair_lineage_cycle", str(raised.exception))

    def test_two_sources_are_still_ambiguous(self):
        with self.assertRaises(brain_progress.EffectRefused) as raised:
            self.walk([("m", "a"), ("m", "b")], sources=("a", "b"))
        self.assertIn("repair_lineage_ambiguous", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
