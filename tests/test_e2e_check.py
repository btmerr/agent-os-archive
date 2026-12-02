"""The hourly end-to-end check's state machine (tools/e2e_check.py), over a fake API."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "tools" / "e2e_check.py"
_spec = importlib.util.spec_from_file_location("e2e_check_under_test", SOURCE)
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

T0 = 1_800_000_000.0


class FakeApi:
    def __init__(self):
        self.calls, self.job, self.mission, self.cards = [], {"status": "running", "attempt": 1}, {}, []
        self.refuse = {}
        self.jobs = []

    def call(self, method, path, body=None):
        if path == "/jobs?limit=50":
            return 200, self.jobs
        self.calls.append((method, path, body))
        if path in self.refuse:
            return self.refuse[path]
        if (method, path) == ("POST", "/backlog"):
            return 200, {"id": "idea-1"}
        if (method, path) == ("POST", "/backlog/idea-1/plan"):
            return 200, {"job_id": "job-1", "status": "queued"}
        if path == "/jobs/job-1":
            return 200, self.job
        if path == "/missions/m-1/approve":
            self.mission = {**self.mission, "state": "APPROVED"}
            return 200, {"state": "APPROVED"}
        if (method, path) == ("POST", "/backlog/idea-1/retire"):
            return 200, {"status": "retired"}
        if path.startswith("/missions/") and path.endswith("/cancel"):
            return 200, {"state": "CANCELLED"}
        if path.startswith("/missions/") and method == "GET":
            return 200, self.mission
        if path == "/decisions":
            return 200, self.cards
        raise AssertionError((method, path))


class RaisingApi(FakeApi):
    error_path = None
    error_text = "planning transport unavailable"

    def call(self, method, path, body=None):
        response = super().call(method, path, body)
        if path == self.error_path:
            raise OSError(self.error_text)
        return response


class EndToEndCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "repositories.json").write_text(json.dumps({"repositories": {
            "github.com/btmerr/agentos-textstats-trial-20260912": {
                "slug": check.REPOSITORY, "status": "linked", "root": "/data/agentos/repositories/5"}}}))
        self.api = FakeApi()

    def tick(self, now):
        return check.tick(self.root, now, api=self.api)

    def results(self):
        path = self.root / check.RESULTS
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_a_start_error_after_queueing_ends_on_the_next_tick_and_restarts_hourly(self):
        self.api = RaisingApi()
        self.api.error_path = "/backlog/idea-1/plan"
        self.assertEqual(self.tick(T0)["status"], "running")
        self.assertEqual([path for _, path, _ in self.api.calls],
                         ["/backlog", "/backlog/idea-1/plan"])
        self.api.calls.clear()
        self.assertEqual(self.tick(T0 + 60)["status"], "idle")
        [record] = self.results()
        self.assertEqual(record["outcome"], "failed")
        self.assertEqual(record["reason"], "start failed: OSError: planning transport unavailable")
        self.assertEqual(record["finished_at"], T0 + 60)
        self.assertEqual(self.api.calls, [], "a failed start ends without another API call")
        self.tick(T0 + check.INTERVAL_SECONDS - 1)
        self.assertEqual(self.api.calls, [])
        self.api.error_path = None
        self.tick(T0 + check.INTERVAL_SECONDS)
        self.assertEqual(self.api.calls[0][0:2], ("POST", "/backlog"))

    def test_saved_runs_without_a_job_or_mission_end_with_the_start_error(self):
        for stage in ("start", "queue", "plan"):
            with self.subTest(stage=stage):
                run = {"started_at": T0, "stage": stage, "idea_id": "idea-1",
                       "error": "OSError: original start failure"}
                (self.root / check.STATE).write_text(json.dumps({"last_started": T0, "run": run}))
                self.assertEqual(self.tick(T0 + 60)["status"], "idle")
                record = self.results()[-1]
                self.assertEqual((record["outcome"], record["stage"], record["idea_id"]),
                                 ("failed", stage, "idea-1"))
                self.assertEqual(record["reason"], "start failed: OSError: original start failure")
                self.assertIsNone(json.loads((self.root / check.STATE).read_text())["run"])
        self.assertEqual({call[0:2] for call in self.api.calls}, {("POST", "/backlog/idea-1/retire")},
                         "the only call closes the Idea the failed start left behind")

    def test_a_second_exception_keeps_the_first_recorded_error(self):
        self.api = RaisingApi()
        self.tick(T0)
        self.api.error_path = "/jobs/job-1"
        self.tick(T0 + 60)
        first = json.loads((self.root / check.STATE).read_text())["run"]["error"]
        self.assertEqual(first, "OSError: planning transport unavailable")
        self.api.error_text = "second transport failure"
        self.assertEqual(self.tick(T0 + 120)["status"], "running")
        saved = json.loads((self.root / check.STATE).read_text())["run"]
        self.assertEqual(saved["error"], first)
        self.assertEqual(len([call for call in self.api.calls if call[1] == "/jobs/job-1"]), 2)

    def test_the_idea_pins_its_verification_commands(self):
        """2026-11-01: a planner-added `git diff --name-only HEAD` check failed the committed candidate."""
        import subprocess
        import sys
        import time
        stamp = "2026-11-01T16:46:52Z"
        commands = check.verification_commands(stamp)
        text = check.idea_text(T0)
        pinned = check.verification_commands(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(T0)))
        self.assertIn(json.dumps(pinned), text)
        self.assertIn("no others", text)
        self.assertFalse(any("HEAD" in " ".join(argv) for argv in commands))
        # Readiness must accept the pinned commands, or the planner stops to ask (2026-11-05).
        from agentos import spec_gate
        self.assertEqual(spec_gate._hermetic_verification(
            {"verification_commands": commands}, [])["status"], "passed")
        last_line = commands[1]
        (self.root / "E2E_CHECK.md").write_text(f"check earlier\ncheck {stamp}\n", encoding="utf-8")
        run = lambda: subprocess.run([sys.executable, *last_line[1:]], cwd=self.root).returncode
        self.assertEqual(run(), 0)
        (self.root / "E2E_CHECK.md").write_text("check other\n", encoding="utf-8")
        self.assertEqual(run(), 1)

    def test_a_run_goes_from_queue_to_merge_and_records_a_pass(self):
        started = self.tick(T0)
        self.assertEqual(started["status"], "running")
        queued = self.api.calls[0]
        self.assertEqual(queued[2]["repo_root"], "/data/agentos/repositories/5")
        self.assertIn("E2E_CHECK.md", queued[2]["text"])
        self.assertEqual(self.api.calls[1], ("POST", "/backlog/idea-1/plan", check.PLAN))
        self.assertEqual(self.tick(T0 + 60)["stage"], "planning running attempt 1")
        self.api.job = {"status": "done", "result": {"mission_id": "m-1", "state": "SPEC_READY"}}
        self.tick(T0 + 120)
        self.api.mission = {"state": "SPEC_READY", "mission_digest": "sha256:d",
                            "mission": {"payload": {"repository": {"base_commit": "b" * 40}}}}
        self.tick(T0 + 180)
        self.assertIn(("POST", "/missions/m-1/approve", {"digest": "sha256:d", "base_commit": "b" * 40}),
                      self.api.calls)
        self.api.mission = {"state": "MERGED"}
        summary = self.tick(T0 + 1800)
        self.assertEqual((summary["status"], summary["passed_in_a_row"]), ("idle", 1))
        self.assertEqual([r["outcome"] for r in self.results()], ["passed"])
        self.assertIsNone(check.page(summary))
        self.api.calls.clear()
        self.tick(T0 + 1900)
        self.assertEqual(self.api.calls, [], "the next run waits for the hourly interval")
        self.tick(T0 + check.INTERVAL_SECONDS)
        self.assertEqual(self.api.calls[0][1], "/backlog", "an hour after the last start, a new run")

    def test_failures_are_recorded_cancelled_and_paged_after_two(self):
        self.tick(T0)
        self.api.job = {"status": "done", "result": {"mission_id": "m-1"}}
        self.tick(T0 + 60)
        self.api.mission = {"state": "RUNNING", "blocked_reason": "queued: engine codex at capacity (1)"}
        summary = self.tick(T0 + check.RUN_LIMIT_SECONDS + 1)
        self.assertEqual(summary["recent"][-1]["outcome"], "failed")
        self.assertIn("no merge within 90 min", summary["recent"][-1]["reason"])
        self.assertIn(("POST", "/missions/m-1/cancel"), [(m, p) for m, p, _ in self.api.calls],
                      "a stuck check Build is cancelled so it frees the file the next run edits")
        self.assertIsNone(check.page(summary), "one failure does not page")
        self.api.refuse["/backlog"] = (503, {"error": "read_unavailable"})
        summary = self.tick(T0 + check.INTERVAL_SECONDS + 1)
        self.assertIn("queue refused: HTTP 503", summary["recent"][-1]["reason"])
        self.assertIn("failed twice", check.page(summary))

    def test_a_delivered_check_that_failed_is_cancelled_as_superseded_by_the_next_pass(self):
        self.tick(T0)
        self.api.job = {"status": "done", "result": {"mission_id": "m-1"}}
        self.tick(T0 + 60)
        self.api.mission = {"state": "DRAFT_READY"}
        self.api.refuse["/missions/m-1/cancel"] = (409, {"error": "supersession.reference_required"})
        self.tick(T0 + check.RUN_LIMIT_SECONDS + 1)
        self.assertEqual(json.loads((self.root / check.STATE).read_text())["stale"], ["m-1"])
        del self.api.refuse["/missions/m-1/cancel"]
        self.api.job = {"status": "done", "result": {"mission_id": "m-2"}}
        self.tick(T0 + check.INTERVAL_SECONDS * 2)
        self.tick(T0 + check.INTERVAL_SECONDS * 2 + 60)
        self.assertEqual(len([call for call in self.api.calls if call[1] == "/missions/m-1/cancel"]), 1,
                         "a delivered Build gets no plain cancel while it waits")
        self.api.mission = {"state": "MERGED"}
        self.api.calls.clear()
        self.tick(T0 + check.INTERVAL_SECONDS * 2 + 120)
        self.assertEqual(self.api.calls[-1], ("POST", "/missions/m-1/cancel", {
            "superseded_by": "m-2",
            "reason": {"tag": "base_moved", "note": "a later end-to-end check merged: m-2"}}))
        self.assertEqual(json.loads((self.root / check.STATE).read_text())["stale"], [])

    def stale(self, *missions):
        (self.root / check.STATE).write_text(json.dumps({"last_started": T0, "stale": list(missions)}))

    def saved_stale(self):
        return json.loads((self.root / check.STATE).read_text())["stale"]

    def test_a_refused_stale_build_gets_the_plain_cancel_each_tick_until_it_is_cancelled(self):
        self.stale("v")
        self.api.refuse.update({"/missions/v": (200, {"state": "VERIFYING"}),
                                "/missions/v/cancel": (409, {"error": "mission.not_cancellable"})})
        for minute in (1, 2):
            self.api.calls.clear()
            self.tick(T0 + 60 * minute)
            self.assertEqual(self.api.calls, [
                ("GET", "/missions/v", None),
                ("POST", "/missions/v/cancel", {"reason": "a stale end-to-end check Build"})])
            self.assertEqual(self.saved_stale(), ["v"], "a refused cancel stays listed")
        del self.api.refuse["/missions/v/cancel"]
        self.tick(T0 + 180)
        self.assertEqual(self.saved_stale(), [])
        self.api.calls.clear()
        self.tick(T0 + 240)
        self.assertEqual(self.api.calls, [], "a retired Build is not read again")

    def test_a_merged_or_cancelled_stale_build_is_dropped_without_a_cancel(self):
        self.stale("a", "b")
        self.api.refuse.update({"/missions/a": (200, {"state": "MERGED"}),
                                "/missions/b": (200, {"state": "CANCELLED"})})
        self.tick(T0 + 60)
        self.assertEqual(self.api.calls, [("GET", "/missions/a", None), ("GET", "/missions/b", None)])
        self.assertEqual(self.saved_stale(), [])

    def test_a_delivered_stale_build_waits_for_the_next_pass_without_a_plain_cancel(self):
        self.stale("d")
        self.api.refuse["/missions/d"] = (200, {"state": "DRAFT_READY"})
        self.tick(T0 + 60)
        self.tick(T0 + 120)
        self.assertEqual(self.api.calls, [("GET", "/missions/d", None)] * 2)
        self.assertEqual(self.saved_stale(), ["d"])

    def test_a_failed_read_keeps_stale_builds_and_the_run_outcome(self):
        self.stale("a", "b")
        self.api.refuse.update({"/missions/a": (503, {"error": "read_unavailable"}),
                                "/missions/b": (200, {"state": "MERGED"})})
        self.tick(T0 + 60)
        self.assertEqual(self.saved_stale(), ["a"], "an unread Build is kept; the others still retire")
        self.assertNotIn("/missions/a/cancel", [path for _, path, _ in self.api.calls])
        self.api = RaisingApi()
        self.api.error_path = "/missions/a"
        self.stale("a", "b")
        state = json.loads((self.root / check.STATE).read_text())
        state["run"] = {"started_at": T0, "stage": "build", "idea_id": "idea-1", "mission_id": "m-1"}
        (self.root / check.STATE).write_text(json.dumps(state))
        self.api.mission = {"state": "FAILED", "blocked_reason": "verification failed"}
        summary = self.tick(T0 + 120)
        self.assertEqual(self.saved_stale(), ["a", "b"], "a transport error keeps them for the next tick")
        self.assertEqual((summary["status"], summary["recent"][-1]["outcome"], summary["recent"][-1]["reason"]),
                         ("idle", "failed", "Build FAILED: verification failed"))
        self.assertEqual(self.results()[-1]["reason"], "Build FAILED: verification failed")

    def test_a_superseding_cancel_is_tried_again_only_after_a_server_or_transport_error(self):
        self.api.refuse.update({"/missions/a/cancel": (503, {}), "/missions/b/cancel": (409, {})})
        self.assertEqual(check._supersede(self.api, ["a", "b", "c"], "m-2"), ["a"],
                         "a refusal is final; a server error is tried again")
        raising = RaisingApi()
        raising.error_path = "/missions/b/cancel"
        self.assertEqual(check._supersede(raising, ["a", "b", "c"], "m-2"), ["b", "c"],
                         "a transport error keeps the rest for the next pass")

    def test_an_owner_card_that_stays_fails_the_run(self):
        self.tick(T0)
        self.api.job = {"status": "done", "result": {"mission_id": "m-1"}}
        self.tick(T0 + 60)
        self.api.mission = {"state": "VERIFYING"}
        self.api.cards = [{"decision_id": "d-1", "mission_id": "m-1", "title": "Resume once?"},
                          {"decision_id": "d-2", "mission_id": "other", "title": "Not ours"}]
        self.assertEqual(self.tick(T0 + 120)["status"], "running")
        summary = self.tick(T0 + 120 + check.CARD_GRACE_SECONDS)
        self.assertIn("owner card", summary["recent"][-1]["reason"])
        self.assertIn("Resume once?", summary["recent"][-1]["reason"])

    def test_planning_and_build_failures_end_the_run_with_their_reason(self):
        self.tick(T0)
        self.api.job = {"status": "error", "retry_available": False, "error": {"code": "oracle.turn_timeout"}}
        self.assertIn("planning failed: oracle.turn_timeout", self.tick(T0 + 60)["recent"][-1]["reason"])
        self.tick(T0 + check.INTERVAL_SECONDS)
        self.api.job = {"status": "done", "result": {"mission_id": "m-1"}}
        self.tick(T0 + check.INTERVAL_SECONDS + 60)
        self.api.mission = {"state": "FAILED", "blocked_reason": "verification failed"}
        reason = self.tick(T0 + check.INTERVAL_SECONDS + 120)["recent"][-1]["reason"]
        self.assertEqual(reason, "Build FAILED: verification failed")

    def test_a_run_that_ends_without_a_build_retires_its_idea(self):
        self.tick(T0)
        self.api.job = {"status": "done", "result": {"state": "PLANNING", "message": "1. Which command?"}}
        self.assertIn("planning ended without a Build", self.tick(T0 + 60)["recent"][-1]["reason"])
        retired = [body for method, path, body in self.api.calls if path == "/backlog/idea-1/retire"]
        self.assertEqual(len(retired), 1)
        self.assertIn("end-to-end check failed: planning ended without a Build", retired[0]["reason"])
        self.api.calls.clear()
        self.tick(T0 + check.INTERVAL_SECONDS)
        self.api.job = {"status": "done", "result": {"mission_id": "m-1"}}
        self.tick(T0 + check.INTERVAL_SECONDS + 60)
        self.api.mission = {"state": "FAILED", "blocked_reason": "verification failed"}
        self.tick(T0 + check.INTERVAL_SECONDS + 120)
        self.assertNotIn("/backlog/idea-1/retire", [path for _, path, _ in self.api.calls], "a Build closes its own Idea")

    def test_disabled_unlinked_and_tokenless_cores_do_nothing(self):
        (self.root / check.DISABLED).write_text("")
        self.assertEqual(self.tick(T0), {"status": "disabled"})
        (self.root / check.DISABLED).unlink()
        self.assertEqual(check.tick(self.root, T0)["status"], "unconfigured", "no agent token: no call")
        (self.root / "repositories.json").write_text("{}")
        summary = self.tick(T0)
        self.assertIn("is not linked", summary["recent"][-1]["reason"])
        self.assertEqual(self.api.calls, [])


class OutageSkipTest(EndToEndCheckTest):
    """2026-10-30: runs failed for 90 minutes into a parked fleet and held releases."""

    @staticmethod
    def planning_job(status, finished_at, engine="claude"):
        return {"kind": "plan_queued_idea", "status": status, "finished_at": finished_at,
                "meta": {"engine": engine}}

    def test_a_failing_planning_engine_skips_and_retries_in_ten_minutes(self):
        self.api.jobs = [self.planning_job("error", T0 - 60 * n) for n in (1, 2, 3)]
        summary = self.tick(T0)
        self.assertEqual(summary["status"], "idle")
        [record] = self.results()
        self.assertEqual((record["outcome"], record["reason"]),
                         ("skipped", "planning on claude failed 3 times in a row"))
        self.assertEqual(self.api.calls, [])
        self.tick(T0 + check.SKIP_RETRY_SECONDS - 1)
        self.assertEqual(len(self.results()), 1)
        self.tick(T0 + check.SKIP_RETRY_SECONDS)
        self.assertEqual(len(self.results()), 2)

    def test_a_recent_success_an_old_outage_or_another_engine_never_skips(self):
        failed = [self.planning_job("error", T0 - 60 * n) for n in (2, 3, 4)]
        for jobs, now in ((failed + [self.planning_job("done", T0 - 60)], T0),
                          (failed, T0 + check.PLANNING_WINDOW_SECONDS),
                          ([self.planning_job("error", T0 - 60 * n, "codex") for n in (1, 2, 3)], T0)):
            self.api.jobs = jobs
            self.assertIsNone(check.skip_reason(self.root, self.api, now))

    def test_a_pending_release_or_idle_hold_skips(self):
        (self.root / check.PENDING_RELEASE).write_text("{}")
        self.tick(T0)
        (self.root / check.PENDING_RELEASE).unlink()
        (self.root / check.DEPLOY_STATE).write_text(json.dumps({"idle_hold": {"commit": "c"}}))
        self.tick(T0 + check.SKIP_RETRY_SECONDS)
        self.assertEqual([r["reason"] for r in self.results()],
                         ["a core release is pending", "the core release is waiting for idle"])

    def test_three_skips_page_and_a_skip_never_hides_two_failures(self):
        recent = [{"outcome": "failed", "reason": "a"}, {"outcome": "skipped", "reason": "s"},
                  {"outcome": "failed", "reason": "b"}]
        self.assertIn("failed twice", check.page({"recent": recent}))
        skips = [{"outcome": "passed"}] + [{"outcome": "skipped", "reason": "codex down"}] * 3
        self.assertIn("skipped 3 times", check.page({"recent": skips}))
        self.assertIsNone(check.page({"recent": skips[:-1]}))

    def test_release_waits_never_page_but_never_hide_other_skips(self):
        waits = [{"outcome": "skipped", "reason": reason} for reason in check.RELEASE_WAITS] * 3
        self.assertIsNone(check.page({"recent": [{"outcome": "passed"}] + waits}))
        down = [{"outcome": "skipped", "reason": "codex down"}] * 2
        self.assertIn("skipped 3 times", check.page({"recent": down + waits + down[:1]}))

    def test_a_planning_error_the_sweep_will_not_retry_ends_the_run_now(self):
        self.tick(T0)
        self.api.job = {"status": "error", "attempt": 1, "retry_available": True,
                        "error": {"code": "worker_outcome_unknown",
                                  "detail": {"code": "oracle.transport_unavailable"}}}
        self.assertEqual(self.tick(T0 + 60)["status"], "running")
        self.api.job = {**self.api.job, "attempt": 3}
        self.tick(T0 + 120)
        self.assertEqual(self.results()[-1]["reason"], "planning failed: worker_outcome_unknown")
        self.tick(T0 + check.INTERVAL_SECONDS + 200)
        self.api.job = {"status": "error", "attempt": 1, "retry_available": True,
                        "error": {"code": "oracle.spec_readiness_blocked"}}
        self.tick(T0 + check.INTERVAL_SECONDS + 260)
        self.assertEqual(self.results()[-1]["reason"], "planning failed: oracle.spec_readiness_blocked")

    def test_a_release_cut_plan_whose_publication_was_rolled_back_ends_the_run_now(self):
        self.tick(T0)
        rolled_back = {"status": "error", "attempt": 2, "retry_available": True, "finished_at": T0 + 60,
                       "error": {"code": "planning.reconciled_without_proposal",
                                 "detail": {"disposition": "partial_publication_rolled_back", "idea_requeued": True}}}
        self.api.job = {**rolled_back, "error": {"code": "planning.reconciled_without_proposal"}}
        self.assertEqual(self.tick(T0 + 120)["status"], "running", "a plain reconcile is retried by the sweep")
        self.api.job = rolled_back
        self.tick(T0 + 180)
        self.assertEqual(self.results()[-1]["reason"], "planning failed: planning.reconciled_without_proposal",
                         "the sweep never retries a rolled-back publication, so the run ends at once")


if __name__ == "__main__":
    unittest.main()
