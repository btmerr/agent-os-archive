"""Feature status is computed from evidence and rendered without hand edits.

Fakes stand in for the core; git reads use this checkout's HEAD.
"""

import unittest
from unittest import mock

from tools import feature_status


def infra(**overrides):
    value = {"deploy": {"deployed_commit": "a" * 40, "failed_candidate": None},
             "worker": {"heartbeat_age_seconds": 4},
             "watchdog_age_seconds": 30,
             "watchdog": {"context": {"e2e_check": {"recent": [
                 {"outcome": "skipped"}, {"outcome": "passed"}]}}}}
    value.update(overrides)
    return value


class LiveCheckTest(unittest.TestCase):
    def fetcher(self, payload, status=200):
        def fetch(path):
            if path == "/api/v1/infra-status":
                return status, payload
            return 200, {}
        return fetch

    def test_healthy_core_passes_every_check(self):
        results = feature_status.live_checks(self.fetcher(infra()),
                                             core=lambda _: '{"status": "ready", "age_seconds": 60}')
        for name in ("agent_api", "e2e_check", "deploy_current", "worker_heartbeat", "watchdog_fresh",
                     "factory_report"):
            with self.subTest(check=name):
                self.assertEqual(results[name], "pass")
        self.assertEqual(results["_deployed"], "a" * 40)

    def test_skipped_end_to_end_runs_do_not_count_and_failures_fail(self):
        failed = infra(watchdog={"context": {"e2e_check": {"recent": [
            {"outcome": "skipped"}, {"outcome": "failed"}, {"outcome": "passed"}]}}})
        results = feature_status.live_checks(self.fetcher(failed), core=lambda _: "")
        self.assertEqual(results["e2e_check"], "fail")
        self.assertEqual(results["factory_report"], "unknown")

    def test_a_failed_candidate_old_heartbeat_and_stale_report_fail(self):
        bad = infra(deploy={"deployed_commit": "a" * 40, "failed_candidate": {"commit": "b" * 40}},
                    worker={"heartbeat_age_seconds": 900})
        results = feature_status.live_checks(self.fetcher(bad),
                                             core=lambda _: '{"status": "stale", "age_seconds": 400000}')
        self.assertEqual((results["deploy_current"], results["worker_heartbeat"], results["factory_report"]),
                         ("fail", "fail", "fail"))

    def test_an_unreachable_core_is_unknown_not_failing(self):
        results = feature_status.live_checks(lambda path: (0, None), core=lambda _: "")
        self.assertEqual({results[name] for name in ("agent_api", "e2e_check", "deploy_current")}, {"unknown"})


class DecisionsAndChangesTest(unittest.TestCase):
    def test_open_decisions_come_oldest_first_and_an_unreachable_core_is_unknown(self):
        rows = [{"title": "Approve mission: B", "created_at": "2026-11-07T19:00:00Z"},
                {"title": "Reviewed change is still open", "kind": "delivery_recovery",
                 "created_at": "2026-11-07T18:00:00Z"}]
        decisions = feature_status.open_decisions(lambda path: (200, rows))
        self.assertEqual([(row["kind"], row["title"]) for row in decisions],
                         [("delivery_recovery", "Reviewed change is still open"), ("approval", "Approve mission: B")])
        self.assertIsNone(feature_status.open_decisions(lambda path: (503, None)))

    def test_the_page_lists_decisions_and_recent_commits_escaped(self):
        status = feature_status.compute("HEAD", observed_at="2026-11-07T20:00Z", decisions=[
            {"title": "Approve <b>this</b>", "kind": "approval", "created_at": "2026-11-07T19:00:00Z"}])
        self.assertTrue(status["changes"])
        self.assertEqual(status["changes"][0]["commit"], feature_status.git("log", "-1", "--format=%h", "HEAD").strip())
        markdown, page = feature_status.render_markdown(status), feature_status.render_html(status)
        self.assertIn("approval: Approve <b>this</b>", markdown)
        self.assertIn("Approve &lt;b&gt;this&lt;/b&gt;", page)
        self.assertIn(status["changes"][0]["subject"][:20], markdown)
        self.assertIn("Unknown: the core was not read.",
                      feature_status.render_markdown(feature_status.compute("HEAD", observed_at="x")))


class ComputeTest(unittest.TestCase):
    def test_absent_requirement_observation_is_unknown_in_both_formats(self):
        status = feature_status.compute("HEAD", requirements={"E02": (7, 2)})
        for rendered in (feature_status.render_markdown(status), feature_status.render_html(status)):
            self.assertIn("unknown", rendered)
            self.assertIn("2 of 7", rendered)
            self.assertNotIn("not queued", rendered)

    def test_states_come_from_files_deployment_and_checks(self):
        with mock.patch.object(feature_status, "newest_change", return_value="c" * 40), \
                mock.patch.object(feature_status, "contains", return_value=True):
            status = feature_status.compute("HEAD", checks={"_deployed": "d" * 40, "agent_api": "pass",
                                                            "factory_report": "fail"},
                                            requirements={"E02": (7, 2)})
        states = {row["id"]: row["state"] for row in status["features"]}
        self.assertEqual(states["FEAT-015"], "check_passing")
        self.assertEqual(states["FEAT-023"], "check_failing")
        self.assertEqual(states["FEAT-003"], "deployed")
        self.assertRegex(status["observed_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z$")
        e02 = next(row for row in status["roadmap"] if row["id"] == "E02")
        self.assertEqual((e02["requirements"], e02["delivered"]), (7, 2))

    def test_code_not_yet_on_the_core_is_on_main_not_deployed(self):
        with mock.patch.object(feature_status, "newest_change", return_value="c" * 40), \
                mock.patch.object(feature_status, "contains", return_value=False):
            status = feature_status.compute("HEAD", checks={"_deployed": "d" * 40, "agent_api": "pass"})
        self.assertEqual(next(row for row in status["features"] if row["id"] == "FEAT-015")["state"], "on_main")

    def test_offline_status_renders_without_a_core(self):
        status = feature_status.compute("HEAD", observed_at="2026-11-07T20:00Z")
        markdown = feature_status.render_markdown(status)
        page = feature_status.render_html(status)
        self.assertIn("FEAT-001", markdown)
        self.assertIn("unknown", markdown)
        self.assertNotIn("not queued", markdown)
        self.assertIn("Observed 2026-11-07T20:00Z", markdown)
        self.assertIn("<title>Agent OS feature status</title>", page)
        self.assertNotIn("{", page.split("<body>", 1)[1].split("</style>")[0] if "</style>" in page else "")


if __name__ == "__main__":
    unittest.main()
