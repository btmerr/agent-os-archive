"""The nightly query cost guard: schedule, record and page, and one always-destroyed Machine.

Socket-free: policy, clone, graph, pager, image build and Fly transport are seams.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from agentos import cost_guard_nightly as nightly, nightly_gate, policy
from agentos.runner.fly_gate import InfrastructureFailure
from tools import query_cost_guard as guard

COMMIT = "d" * 40
DAY = 1_800_000_000.0 - 1_800_000_000.0 % 86400  # 00:00 UTC
AFTER_HOUR = DAY + nightly.RUN_HOUR_UTC * 3600 + 60


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.addCleanup(temporary.cleanup)
        self.state_root = Path(temporary.name)
        self.hour, self.used, self.ceiling = 9, 0.0, 600
        self.service = SimpleNamespace(
            state_root=self.state_root, graph=mock.Mock(),
            remote_transport=SimpleNamespace(fly=SimpleNamespace(
                ledger=SimpleNamespace(used_minutes=lambda: self.used))))
        store = mock.Mock()
        store.get_int.side_effect = lambda key: self.hour if key == nightly_gate.HOUR_KEY else self.ceiling
        self.enterContext(mock.patch.object(policy, "PolicyStore", return_value=store))
        self.enterContext(mock.patch.object(nightly_gate, "own_clone_root", return_value=self.state_root))
        self.pager = self.enterContext(mock.patch("agentos.system_health.page_condition"))
        self.runs = []

    def run_once(self, now, result=None, fetch=None):
        def run(state_root, root, commit):
            self.runs.append(commit)
            return result or {"passed": True, "cost_guard": {"new": [], "fixed": [], "missing": 0},
                              "machine_seconds": 3600}
        return nightly.maybe_run(self.service, now=now, run=run, start=lambda work: work(),
                                 fetch=fetch or (lambda root: COMMIT))

    def state(self):
        return json.loads(nightly.state_path(self.state_root).read_text())

    def test_one_run_a_day_after_the_hour(self):
        self.assertIsNone(self.run_once(AFTER_HOUR - 3600))
        self.assertEqual(self.run_once(AFTER_HOUR), {"status": "started", "commit": COMMIT})
        self.assertIsNone(self.run_once(AFTER_HOUR + 7200))
        self.assertEqual(self.runs, [COMMIT])
        self.assertEqual((self.state()["status"], self.state()["estimated_usd"]),
                         ("clean", round(nightly.HOURLY_USD, 2)))
        self.assertEqual(self.run_once(AFTER_HOUR + 86400)["status"], "started")
        # The nightly gate's disabled hour turns this off too.
        self.hour = -1
        self.assertIsNone(self.run_once(AFTER_HOUR + 2 * 86400))

    def test_a_short_budget_or_failed_fetch_retries_after_an_hour(self):
        self.used = self.ceiling
        self.assertEqual(self.run_once(AFTER_HOUR)["status"], "skipped")
        self.used = 0.0
        self.assertIsNone(self.run_once(AFTER_HOUR + 60))

        def broken(root):
            raise OSError("no network")
        self.assertEqual(self.run_once(AFTER_HOUR + 3600, fetch=broken)["status"], "fetch_failed")
        self.assertIn("no network", self.state()["reason"])
        self.assertEqual(self.run_once(AFTER_HOUR + 7200)["status"], "started")
        self.assertEqual(self.runs, [COMMIT])

    def test_only_a_new_offender_pages_and_a_clean_run_withdraws(self):
        offender = {"site": "agentos/storage/x.py:1", "digest": "ab" * 8, "rules": ["cost"],
                    "function": "read", "total_cost": 5_000_000, "peak": 50.0}
        self.run_once(AFTER_HOUR, {"passed": False, "machine_seconds": 4000,
                                   "cost_guard": {"new": [offender], "fixed": [], "missing": 3}})
        (page,) = self.pager.call_args_list
        self.assertEqual(page.args[1], nightly.CONDITION)
        self.assertEqual(page.kwargs["episode"], f"{nightly.CONDITION}.{COMMIT[:12]}")
        self.assertIn("agentos/storage/x.py:1", page.kwargs["message"])
        (event,) = [call.args[1] for call in self.service.graph.put_node.call_args_list]
        self.assertEqual((event["kind"], event["status"], event["machine_seconds"]),
                         (nightly.EVENT_KIND, "new_offender", 4000))
        # A fixed allowlist entry is recorded, never paged; the clean run withdraws.
        self.run_once(AFTER_HOUR + 86400, {"passed": True, "machine_seconds": 3000,
                                           "cost_guard": {"new": [], "fixed": [offender], "missing": 0}})
        self.assertEqual(self.pager.call_args_list[-1], mock.call(self.service, nightly.CONDITION, cleared=True))
        self.assertEqual(self.state()["fixed"], 1)

    def test_an_offender_near_a_limit_pages_only_when_new_two_runs_in_a_row(self):
        # Plans are estimates over a seeded fixture: one night over the
        # budget by a fifth is not yet a page.
        near = {"site": "agentos/storage/y.py:2", "digest": "cd" * 8, "rules": ["cost"],
                "function": "read", "total_cost": 120_000, "peak": 1.2}
        result = {"passed": False, "machine_seconds": 3000,
                  "cost_guard": {"new": [near], "fixed": [], "missing": 0}}
        self.run_once(AFTER_HOUR, result)
        self.pager.assert_not_called()
        self.assertEqual((self.state()["status"], self.state()["new_digests"]),
                         ("unconfirmed_offender", [near["digest"]]))
        self.run_once(AFTER_HOUR + 86400, result)
        (page,) = self.pager.call_args_list
        self.assertIn("agentos/storage/y.py:2", page.kwargs["message"])

    def test_an_infrastructure_failure_records_without_paging_or_withdrawing(self):
        def run(state_root, root, commit):
            raise InfrastructureFailure("create", "no capacity")
        nightly.maybe_run(self.service, now=AFTER_HOUR, run=run, start=lambda work: work(),
                          fetch=lambda root: COMMIT)
        self.assertEqual((self.state()["status"], self.state()["error"]),
                         ("failed", "InfrastructureFailure: create: no capacity"))
        self.pager.assert_not_called()


class FlyRunTest(unittest.TestCase):
    def deployer(self, options):
        fake = mock.Mock()
        fake.return_value._prepare_fly_gate.return_value = (options, "token")
        return mock.patch("agentos.deploy.Deployer", fake)

    def run_with(self, transport):
        options = ["--fly-candidate", COMMIT, "--fly-image", "registry.fly.io/app@sha256:" + "e" * 64,
                   "--fly-app", "app", "--fly-region", "lax", "--fly-pool-size", "0"]
        with self.deployer(options), mock.patch.object(nightly, "_stage") as stage:
            stage.return_value.__enter__.return_value = Path("/stage")
            return nightly.run_on_fly(Path("/state"), Path("/clone"), COMMIT,
                                      transport_factory=lambda **kwargs: transport)

    def test_the_machine_runs_the_guard_on_a_larger_guest_and_is_destroyed(self):
        transport = mock.Mock()
        transport.create.return_value = "m1"
        transport.report.return_value = {"schema": "agentos.fly-shard-report.v1", "passed": True,
                                         "cost_guard": {"new": []}}
        result = self.run_with(transport)
        dispatch = transport.create.call_args.args[0]
        self.assertEqual(dispatch.machine_config["init"]["entrypoint"][-1], "tools/query_cost_guard.py")
        self.assertEqual(dispatch.machine_config["init"]["cmd"][0], "nightly")
        self.assertEqual(dispatch.machine_config["guest"], nightly.GUEST)
        self.assertTrue(dispatch.machine_name.startswith("agentos-gate-"))
        self.assertTrue(result["passed"])
        transport.cleanup.assert_called_once_with("m1")

    def test_a_failed_run_still_destroys_its_machine(self):
        transport = mock.Mock()
        transport.create.return_value = "m2"
        transport.stream.side_effect = InfrastructureFailure("stream", "lost")
        transport.cleanup.side_effect = InfrastructureFailure("cleanup", "retained", retain_machine=True)
        with self.assertRaises(InfrastructureFailure):
            self.run_with(transport)
        transport._destroy.assert_called_once_with("m2")

    def test_no_fly_configuration_runs_nothing(self):
        with self.deployer([]), mock.patch.object(nightly, "_stage") as stage:
            stage.return_value.__enter__.return_value = Path("/stage")
            result = nightly.run_on_fly(Path("/state"), Path("/clone"), COMMIT,
                                        transport_factory=mock.Mock())
        self.assertIn("unavailable", result["error"])


class NightlyVerdictTest(unittest.TestCase):
    def test_only_new_offenders_fail_and_the_report_line_is_a_shard_report(self):
        report = {"summary": {"shapes": 400}, "ratchet": {
            "new": [], "fixed": [{"site": "a.py:1", "digest": "f" * 16, "rules": ["cost"]}],
            "missing": [{"digest": "1" * 16}]}}
        summary = guard.nightly_summary(report, {"tests.test_a": 0, "tests.test_b": "skipped"}, {"capture": 9})
        self.assertEqual((summary["new"], len(summary["fixed"]), summary["missing"]), ([], 1, 1))
        self.assertEqual(summary["failed_modules"], ["tests.test_b"])
        modules = guard.nightly_modules()
        self.assertIn("tests.test_storage", modules)
        self.assertTrue(any(name.startswith("tools/postgres_") for name in modules))
        self.assertNotIn("tools/postgres_load_proof.py", modules)


if __name__ == "__main__":
    unittest.main()
