"""Bounded main-red diagnosis against disposable Git and PostgreSQL state."""

from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import deploy, main_red
from agentos.idea_queue import IdeaQueue
from agentos.storage import delivery_execution
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class MainRedTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.name", "Main Red Test")
        git(self.repo, "config", "user.email", "test@example.test")
        self.commits = []
        for index in range(17):
            (self.repo / "value").write_text(str(index))
            git(self.repo, "add", "value")
            git(self.repo, "commit", "-qm", f"change {index}")
            self.commits.append(git(self.repo, "rev-parse", "HEAD"))
        # A side commit must never become the first-parent bisect answer.
        git(self.repo, "switch", "-qc", "side", self.commits[3])
        (self.repo / "side").write_text("side")
        git(self.repo, "add", "side")
        git(self.repo, "commit", "-qm", "side commit")
        self.side = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-q", "main")
        git(self.repo, "merge", "--no-ff", "-qm", "merge side", "side")
        self.commits.append(git(self.repo, "rev-parse", "HEAD"))
        self.state = self.root / "state"
        self.state.mkdir()
        self.queue = IdeaQueue(self.graph, mission_row=lambda _: None)
        self.service = SimpleNamespace(state_root=self.state, graph=self.graph, idea_queue=self.queue)
        self.clock = FakeClock()
        self.calls = []
        self.paths = []
        self.threads = []
        self.addCleanup(self.join_threads)
        self.gate = {"disposition": "canonical_gate_failed", "base": self.commits[-1],
                     "candidate": self.side, "failed_modules": ["tests.test_unrelated"]}
        self.seams = main_red.Seams(
            impact=lambda *_: {"kind": "focused", "modules": ["test_changed"]},
            create_worktree=self.create_worktree, run_module=self.runner,
            deploy_locked=lambda _: False, clock=self.clock)
        self.receipt(self.commits[0], ["tests.test_unrelated"])

    def receipt(self, commit, modules, **extra):
        directory = self.state / "verification-evidence" / "deploy"
        directory.mkdir(parents=True, exist_ok=True)
        data = {"schema": "agentos.deploy-gate-receipt.v1", "binding": {"head_commit": commit},
                "result": {"passed": True, "gate_scope": {"kind": "focused", "modules": modules}}, **extra}
        (directory / f"{commit}.json").write_text(json.dumps(data))

    def create_worktree(self, root, commit):
        path = main_red._create_worktree(root, commit)
        self.paths.append(path)
        return path

    def runner(self, path, module, timeout):
        commit = git(path, "rev-parse", "HEAD")
        self.calls.append((commit, module, timeout))
        self.clock.now += 1
        return {"passed": int((path / "value").read_text()) < 7, "exit_code": 1}

    def join_threads(self):
        for thread in self.threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), thread.name)
        self.assertFalse(any(t.name == "agentos-main-red-triage" and t.is_alive()
                             for t in threading.enumerate()))

    def start(self, *, gate=None, seams=None):
        thread = main_red.start_triage(self.service, self.gate if gate is None else gate,
            run_id="trigger-run", repository_root=self.repo, seams=seams or self.seams)
        if thread is not None:
            self.threads.append(thread)
        return thread

    def finish(self):
        self.join_threads()
        for path in self.paths:
            self.assertFalse(path.exists())
            self.assertFalse(path.parent.exists())
        listed = git(self.repo, "worktree", "list", "--porcelain")
        self.assertEqual(listed.count("worktree "), 1)

    def events(self, kind="main.red"):
        return [node.payload for node in self.graph.iter_type("Event") if node.payload["kind"] == kind]

    def ideas(self):
        return list(self.graph.iter_type("Idea"))

    def test_bisects_first_parent_and_deduplicates_queued_repair(self):
        thread = self.start()
        self.assertTrue(thread.daemon)
        self.assertEqual(thread.name, "agentos-main-red-triage")
        self.finish()
        event, = self.events()
        idea, = self.ideas()
        self.assertEqual(event["module"], "test_unrelated")
        self.assertEqual(event["main_head"], self.commits[-1])
        self.assertEqual(event["last_green"], self.commits[0])
        self.assertEqual(event["first_bad"], self.commits[7])
        self.assertEqual(event["run"], "trigger-run")
        self.assertEqual(event["candidate"], self.side)
        self.assertEqual(len(event["probes"]), len(self.calls))
        self.assertLessEqual(len(self.calls), 8)
        self.assertNotIn(self.side, [call[0] for call in self.calls])
        self.assertIn(self.commits[7], idea.payload["text"])
        self.assertIn("test_unrelated", idea.payload["text"])
        self.assertEqual(idea.payload["status"], "queued")
        self.assertEqual(idea.payload["tags"], ["main-red", "main-red:test_unrelated"])
        calls = len(self.calls)
        self.start()
        self.finish()
        self.assertEqual(len(self.calls), calls)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(len(self.ideas()), 1)

    def test_impacted_module_that_fails_on_main_is_reported_with_either_spelling(self):
        """A module the candidate touches can be red on main too (2026-11-10)."""
        for impacted, failed in [("test_unrelated", "tests.test_unrelated"),
                                 ("tests.test_unrelated", "test_unrelated")]:
            self.start(gate={**self.gate, "failed_modules": [failed]}, seams=replace(
                self.seams, impact=lambda *_: {"kind": "focused", "modules": [impacted]}))
            self.finish()
        event, = self.events()
        self.assertEqual((event["module"], event["first_bad"]), ("test_unrelated", self.commits[7]))
        self.assertEqual(len(self.ideas()), 1)
        first, second = self.events(main_red.TRIAGE_COMPLETE)
        # The second gate finds the repair already queued and still names the module.
        for complete in (first, second):
            self.assertEqual((complete["failed_modules"], complete["main_red_modules"]),
                             (["test_unrelated"], ["test_unrelated"]))

    def test_impacted_module_green_on_main_is_the_candidates_own(self):
        self.start(seams=replace(
            self.seams, impact=lambda *_: {"kind": "focused", "modules": ["test_unrelated"]},
            run_module=lambda *_: {"passed": True}))
        self.finish()
        self.assertEqual(self.events(), [])
        self.assertEqual(self.ideas(), [])
        complete, = self.events(main_red.TRIAGE_COMPLETE)
        self.assertEqual((complete["failed_modules"], complete["main_red_modules"], complete["candidate"]),
                         (["test_unrelated"], [], self.side))

    def test_events_are_linked_to_the_run_when_it_is_a_graph_node(self):
        run = self.graph.put_node("Run", {"state": "DRAFT_READY"}, {"creator": "test"})
        thread = main_red.start_triage(self.service, self.gate, run_id=run.id,
                                       repository_root=self.repo, seams=self.seams)
        self.threads.append(thread)
        self.finish()
        produced = [node.payload["kind"] for _, node in self.graph.neighbors(
            run.id, edge_type="produced", direction="out")]
        self.assertEqual(sorted(produced), ["main.red", main_red.TRIAGE_COMPLETE])

    def test_skips_noncanonical_dispositions(self):
        for disposition in ("green", "canonical_gate_timeout", "canonical_gate_wedged", "operational_failure"):
            self.assertIsNone(self.start(gate={**self.gate, "disposition": disposition}))
        self.assertEqual(self.events(), [])
        self.assertEqual(self.ideas(), [])

    def test_skips_unfocused_plan(self):
        self.start(seams=replace(self.seams, impact=lambda *_: {"kind": "blocked"}))
        self.finish()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.events(), [])
        self.assertEqual(self.ideas(), [])
        complete, = self.events(main_red.TRIAGE_COMPLETE)
        self.assertEqual((complete["failed_modules"], complete["main_red_modules"]), ([], []))

    def test_skips_module_green_on_main(self):
        self.start(seams=replace(self.seams, run_module=lambda *_: {"passed": True}))
        self.finish()
        self.assertEqual(self.events(), [])
        self.assertEqual(self.ideas(), [])

    def test_no_green_receipt_reports_unknown_first_bad(self):
        self.receipt(self.commits[0], ["test_other"])
        self.start()
        self.finish()
        event, = self.events()
        self.assertIsNone(event["last_green"])
        self.assertIsNone(event["first_bad"])
        self.assertIn("No green deploy receipt within 200", self.ideas()[0].payload["text"])
        self.assertEqual(len(self.calls), 1)

    def test_receipt_older_than_200_first_parent_commits_is_ignored(self):
        for index in range(184):
            git(self.repo, "commit", "--allow-empty", "-qm", f"later {index}")
        self.start()
        self.finish()
        event, = self.events()
        self.assertIsNone(event["last_green"])
        self.assertIsNone(event["first_bad"])
        self.assertEqual(len(self.calls), 1)
        self.assertIn("No green deploy receipt within 200", self.ideas()[0].payload["text"])

    def test_later_module_budget_stop_queues_no_earlier_repair(self):
        def runner(path, module, timeout):
            result = self.runner(path, module, timeout)
            if module == "test_z":
                self.clock.now = main_red.TRIAGE_BUDGET_SECONDS + 1
            return result
        self.start(gate={**self.gate, "failed_modules": ["test_unrelated", "test_z"]},
                   seams=replace(self.seams, run_module=runner))
        self.finish()
        event, = self.events()
        self.assertEqual(event["module"], "test_z")
        self.assertEqual(event["status"], "incomplete")
        self.assertEqual(self.ideas(), [])

    def test_queued_module_tag_accepts_tests_prefix(self):
        self.queue.queue("Repair test_unrelated", str(self.repo), "test",
                         tags=["main-red", "main-red:tests.test_unrelated"])
        self.start()
        self.finish()
        self.assertEqual(self.events(), [])
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.ideas()), 1)

    def test_real_runner_scopes_gate_and_reclaims_process_group(self):
        process = mock.Mock(pid=1234, returncode=0)
        with mock.patch.object(main_red.subprocess, "Popen", return_value=process) as popen, \
             mock.patch.object(main_red.os, "killpg") as kill:
            self.assertTrue(main_red._run_module(self.repo, "test_unrelated", 15)["passed"])
        self.assertEqual(popen.call_args.args[0][-2:], ["--gate-module", "test_unrelated"])
        self.assertEqual(popen.call_args.kwargs["cwd"], self.repo)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        process.wait.assert_any_call(timeout=15)
        kill.assert_called_once_with(1234, main_red.signal.SIGKILL)

    def test_receipt_search_is_bounded_and_uses_only_executed_modules(self):
        history = main_red._history(self.repo)
        self.assertNotIn(self.side, history)
        with mock.patch.object(main_red, "_git", return_value="head") as command:
            main_red._history(self.repo)
        self.assertIn("--max-count=201", command.call_args.args)
        self.receipt(self.commits[1], ["test_unrelated"],
                     landing_coverage={"executed_checks": ["test_other"]})
        self.assertEqual(main_red._last_green(self.state, "test_unrelated", history[1:]), self.commits[0])
        self.receipt(self.commits[2], ["test_unrelated"])
        self.assertEqual(main_red._last_green(self.state, "test_unrelated", history[1:]), self.commits[2])

    def test_single_flight_never_waits_or_runs_second_probe(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def held(*args):
            entered.set()
            self.assertTrue(release.wait(timeout=5))
            return self.runner(*args)

        self.start(seams=replace(self.seams, run_module=held))
        try:
            self.assertTrue(entered.wait(timeout=5))
            self.assertIsNone(self.start())
            self.assertEqual(self.calls, [])
            self.assertEqual(self.events("main_red.skipped")[0]["reason"], "triage_running")
        finally:
            release.set()
        self.finish()
        self.assertEqual(len(self.events("main_red.skipped")), 1)

    def test_budget_expiration_records_partial_probe_and_reclaims_worktree(self):
        def expires(*args):
            result = self.runner(*args)
            self.clock.now = main_red.TRIAGE_BUDGET_SECONDS + 1
            return result

        self.start(seams=replace(self.seams, run_module=expires))
        self.finish()
        event, = self.events()
        self.assertEqual(event["status"], "incomplete")
        self.assertEqual(len(event["probes"]), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][2], main_red.TRIAGE_BUDGET_SECONDS)
        self.assertEqual(self.ideas(), [])

    def test_remaining_timeout_shrinks_and_runner_timeout_is_incomplete(self):
        self.start()
        self.finish()
        self.assertEqual([call[2] for call in self.calls],
                         [main_red.TRIAGE_BUDGET_SECONDS - i for i in range(len(self.calls))])
        # Use a different module so deduplication does not suppress the timeout.
        def timeout(*_):
            raise subprocess.TimeoutExpired("gate", 1)
        self.start(gate={**self.gate, "failed_modules": ["test_timeout"]},
                   seams=replace(self.seams, run_module=timeout))
        self.finish()
        event, = [item for item in self.events() if item["module"] == "test_timeout"]
        self.assertEqual(event["status"], "incomplete")
        self.assertEqual(event["probes"][0]["status"], "timeout")
        self.assertEqual(len(self.ideas()), 1)

    def test_exception_cleans_worktree_and_releases_single_flight(self):
        def raises(*_):
            raise RuntimeError("runner failure")
        self.start(seams=replace(self.seams, run_module=raises))
        self.finish()
        self.assertEqual(self.ideas(), [])
        self.start()
        self.finish()
        self.assertEqual(len(self.events()), 1)

    def test_deploy_lock_before_start_and_before_run_stop_triage(self):
        self.assertIsNone(self.start(seams=replace(self.seams, deploy_locked=lambda _: True)))
        self.assertEqual(self.paths, [])
        # Lock becomes held after the detached worktree was created.
        probes = iter([False, False, False, True])
        self.start(seams=replace(self.seams, deploy_locked=lambda _: next(probes)))
        self.finish()
        self.assertEqual(len(self.paths), 1)
        self.assertEqual(self.calls, [])
        self.assertEqual([event["reason"] for event in self.events("main_red.skipped")],
                         ["deploy_lock_held", "deploy_lock_held"])
        self.assertEqual(self.events(), [])
        self.assertEqual(self.ideas(), [])

    def test_lock_probe_matches_fixed_lock_table_rows(self):
        paths = [self.state / name for name in
                 ("continuous-deploy.lock", "candidate-gate.lock", "unrelated.lock")]
        for path in paths:
            path.touch()
        rows = []
        for path in paths:
            stat = path.stat()
            identity = f"{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{stat.st_ino}"
            rows.append(f"1: FLOCK ADVISORY WRITE 1234 {identity} 0 EOF\n")
        for label, text, held in [(paths[0].name, rows[0], True),
                                  (paths[1].name, rows[1], True),
                                  (paths[2].name, rows[2], False),
                                  ("empty", "", False)]:
            with self.subTest(lock_table=label):
                reader = mock.Mock(return_value=text)
                self.assertEqual(main_red._deploy_locked(self.state, lock_table_text=reader), held)
                reader.assert_called_once_with()

    def test_lock_probe_defers_when_lock_table_reader_raises(self):
        for name in ("continuous-deploy.lock", "candidate-gate.lock"):
            (self.state / name).touch()
        reader = mock.Mock(side_effect=OSError("lock table unavailable"))
        self.assertTrue(main_red._deploy_locked(self.state, lock_table_text=reader))
        reader.assert_called_once_with()

    def test_lock_probe_without_lock_files_does_not_read_lock_table(self):
        reader = mock.Mock(side_effect=OSError("lock table unavailable"))
        self.assertFalse(main_red._deploy_locked(self.state, lock_table_text=reader))
        reader.assert_not_called()

    @unittest.skipUnless(Path("/proc/locks").exists(), "Linux read-only lock table")
    def test_real_lock_probe_observes_without_acquiring(self):
        with (self.state / "flock-identity-probe").open("w") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX)
            try:
                stat = os.fstat(probe.fileno())
                identity = (os.major(stat.st_dev), os.minor(stat.st_dev), stat.st_ino)
                rows = main_red._lock_table_text().splitlines()
                if not any(main_red._lock_identity(row) == identity for row in rows):
                    self.skipTest("This platform's lock table does not attribute flocks "
                                  "to the file's stat identity")
            finally:
                fcntl.flock(probe, fcntl.LOCK_UN)
        for name in ("continuous-deploy.lock", "candidate-gate.lock"):
            with (self.state / name).open("w") as lock:
                self.assertFalse(main_red._deploy_locked(self.state))
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    self.assertTrue(main_red._deploy_locked(self.state))
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                self.assertFalse(main_red._deploy_locked(self.state))

    def test_impact_seam_uses_merge_base_to_candidate_range(self):
        with mock.patch.object(main_red, "plan_release_impact", return_value={}) as plan:
            main_red._impact(self.repo, self.commits[5], self.side)
        plan.assert_called_once_with(self.repo, self.commits[3], self.side)

    def hook_inputs(self):
        service = self.service
        service._recorded_lane = mock.Mock(return_value={"workflow_mode": "guarded"})
        service._approved_review_head = mock.Mock(return_value=self.side)
        service._prior_blocked_composition = mock.Mock(return_value=None)
        service._mission_prospective_gate_kwargs = mock.Mock(return_value={})
        service._bump_counter = mock.Mock()
        service._record_merge_blockage = mock.Mock(side_effect=lambda *args, **_: args[4])
        run = SimpleNamespace(id="hook-run")
        mission = SimpleNamespace(id="mission", payload={})
        record = SimpleNamespace(head_commit=self.side, url="https://example.test/pr/1")
        allocation = SimpleNamespace(repository_root=str(self.repo))
        delivery = SimpleNamespace(run=run, mission=mission, pr=object(), record=record, allocation=allocation)
        remote = mock.Mock()
        remote.resolve_merge_inputs.return_value = {"base": self.commits[-1], "candidate": self.side}
        return delivery, remote

    def exercise_hook(self, hook):
        delivery, remote = self.hook_inputs()
        proof = object()
        expected = {"merged": False, "reason": "canonical_gate_failed", "blocker": "composition_gate", "evidence": self.gate}
        original = main_red.start_triage
        def capture(service, gate, **kwargs):
            thread = original(service, gate, **kwargs, seams=self.seams)
            if thread is not None:
                self.threads.append(thread)
            return thread
        with mock.patch.object(main_red, "start_triage", side_effect=capture) as start, \
             mock.patch.object(deploy, "gate_newest_main", return_value=(self.gate, proof, None)), \
             mock.patch.object(delivery_execution, "gate_newest_main", return_value=(self.gate, proof, None)), \
             mock.patch("agentos.protected_acceptance.composition_verifier", return_value={}):
            if hook == "grant":
                result = deploy.merge_grant_delivery(self.service, mission_id="mission", run=delivery.run,
                    mission=delivery.mission, pr=delivery.pr, record=delivery.record, remote=remote,
                    allocation=delivery.allocation, delegated_by="owner", automatic=True)
                self.assertEqual(result, expected)
            else:
                self.assertEqual(delivery_execution.compose(self.service, delivery, remote, "owner"), (proof, expected))
            start.assert_called_once_with(self.service, self.gate, run_id="hook-run", repository_root=str(self.repo))
        self.finish()
        self.assertEqual(len(self.threads), 1)
        self.assertEqual(self.events()[0]["first_bad"], self.commits[7])
        self.assertEqual(len(self.ideas()), 1)

    def test_merge_grant_hook_preserves_blockage_and_joins_triage(self):
        self.exercise_hook("grant")

    def test_native_compose_hook_preserves_blockage_and_joins_triage(self):
        self.exercise_hook("compose")


if __name__ == "__main__":
    unittest.main()
