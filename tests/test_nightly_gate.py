"""Tip-first full-suite diagnostics and bisection, with disposable history and seams.

Native graph tests retain the real paging integration; socket-free history
fixtures stub policy, graph and transport and execute no real gates.
"""
from __future__ import annotations

import copy
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from agentos import nightly_gate, policy
from agentos.deploy import FlyGateUnavailable
from agentos.runner.fly_exec import MINUTES_KEY
from agentos.system_health import OPERATOR_ATTENTION, cards
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

COMMIT = "c" * 40
DAY_START = 1_800_000_000.0 - 1_800_000_000.0 % 86400  # 00:00 UTC


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def receipt(passed, failed=(), wedged=()):
    return {"result": {"passed": passed, "failed_modules": list(failed),
                       "wedged_modules": list(wedged), "duration_seconds": 944.0}}


def persist_receipt(state_root, commit, outcome, *, verdict_changes=None):
    """The Deployer's atomic artifact seam, including all module groups."""
    from agentos.ids import content_digest
    result = copy.deepcopy(outcome["result"])
    failed, wedged = result["failed_modules"], result["wedged_modules"]
    verdict = {"complete": True, "passed": result["passed"],
               "failed_modules": failed, "wedged_modules": wedged,
               "fly_reconciliation_complete": True, "infrastructure_blockers": [],
               "shard_status": [
                   {"modules": ["test_hermetic_a", "test_hermetic_b"], "status": "PASS:fly"},
                   {"modules": failed or ["test_native"],
                    "status": "FAIL:fly" if failed else "PASS:fly"}]}
    verdict.update(verdict_changes or {})
    result.update({"exit_code": 0 if result["passed"] else 1,
                   "gate_scope": {"kind": "full"}, "infrastructure_blockers": []})
    receipt = {"binding": {"head_commit": commit}, "result": result,
               "diagnostics_binding": {"candidate": commit, "verdict_digest": content_digest(verdict)}}
    path = nightly_gate.verdict_path(state_root, commit)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(verdict))
    path.with_name(f"{commit}.json").write_text(json.dumps(receipt))
    return receipt


class NightlyGateTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        # Policy writes open the state root's graph, so it resolves to this project.
        self.configure_native_state(self.root / "state")
        self.service = self.make_service()
        self.state_root = self.service.state_root
        self.service.notifier = mock.Mock()
        clone = self.state_root / "repositories" / "1"
        (clone / ".git").mkdir(parents=True)
        (self.state_root / "repositories.json").write_text(json.dumps({"version": 1, "repositories": {
            "github.com/btmerr/agent-os-v1": {"slug": "btmerr/agent-os-v1", "root": str(clone),
                                              "source": "github", "status": "linked"}}}))
        self.store = policy.PolicyStore(policy.policy_path(self.state_root))
        self.store.set_value(MINUTES_KEY, 600, "test")
        self.gate_calls, self.fetch_calls = [], []
        self.outcome = receipt(True)

    def gate(self, state_root, root, commit):
        self.gate_calls.append(commit)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return persist_receipt(state_root, commit, self.outcome)

    def fetch(self, root):
        self.fetch_calls.append(root)
        return COMMIT

    def tick(self, hour=9, minute=1, day=0):
        now = DAY_START + day * 86400 + hour * 3600 + minute * 60
        return nightly_gate.maybe_run(self.service, now=now, gate=self.gate, fetch=self.fetch,
                                      start=lambda work: work())

    def events(self):
        return [node.payload for node in self.graph.nodes_of_type("Event")
                if node.payload.get("kind") == nightly_gate.EVENT_KIND]

    def cards(self):
        return [card for card in cards(self.graph, OPERATOR_ATTENTION)
                if card.payload["source"] == nightly_gate.SOURCE]

    def state(self):
        return json.loads(nightly_gate.state_path(self.state_root).read_text())

    def test_runs_before_the_hour_and_does_not_repeat_completed_commits(self):
        self.assertEqual(self.tick(hour=8, minute=59), {"status": "started", "commit": COMMIT})
        self.assertEqual(self.gate_calls, [COMMIT])
        self.assertIsNone(self.tick(hour=10))
        self.assertIsNone(self.tick(day=1))
        (event,) = self.events()
        self.assertEqual((event["commit"], event["passed"], event["outcome"]), (COMMIT, True, "passed"))
        self.assertEqual(event["verdict_path"], str(nightly_gate.verdict_path(self.state_root, COMMIT)))
        self.assertIsInstance(event["duration_seconds"], float)
        self.assertEqual(self.cards(), [])
        self.assertEqual((self.state()["cursor"], self.state()["last_green"]), (COMMIT, COMMIT))

    def test_disabled_hour_never_runs(self):
        self.store.set_value(nightly_gate.HOUR_KEY, -1, "test")
        self.assertIsNone(self.tick(hour=23))
        self.assertEqual((self.gate_calls, self.fetch_calls), ([], []))
        self.assertFalse(nightly_gate.state_path(self.state_root).exists())

    def test_enabled_hour_does_not_delay_main_diagnostics(self):
        self.store.set_value(nightly_gate.HOUR_KEY, 15, "test")
        self.assertEqual(self.tick(hour=0)["status"], "started")

    def test_an_empty_verdict_does_not_count_as_completed(self):
        verdict = nightly_gate.verdict_path(self.state_root, COMMIT)
        verdict.parent.mkdir(parents=True)
        verdict.write_text("{}")
        self.assertEqual(self.tick()["status"], "started")
        self.assertEqual(self.gate_calls, [COMMIT])

    def test_a_short_minutes_budget_preserves_the_commit_for_the_next_tick(self):
        ledger = SimpleNamespace(used_minutes=lambda: 450.0)
        self.service.remote_transport = SimpleNamespace(fly=SimpleNamespace(ledger=ledger))
        self.assertEqual(self.tick()["status"], "started")
        self.assertEqual(self.state()["status"], "budget_short")
        self.assertIn("450 of 600", self.state()["reason"])
        self.assertNotIn("cursor", self.state())
        self.assertEqual(self.gate_calls, [])
        ledger.used_minutes = lambda: 100.0
        self.assertEqual(self.tick(minute=6)["status"], "started")
        self.assertEqual(self.gate_calls, [COMMIT])

    def test_an_unreadable_ledger_counts_as_the_ceiling(self):
        def broken():
            raise ValueError("ledger schema")
        self.service.remote_transport = SimpleNamespace(fly=SimpleNamespace(ledger=SimpleNamespace(used_minutes=broken)))
        self.tick()
        self.assertEqual(self.state()["status"], "budget_short")

    def test_red_gate_pages_once_per_commit_with_the_modules(self):
        self.outcome = receipt(False, failed=["test_deploy", "test_worker"])
        self.assertEqual(self.tick()["status"], "started")
        (card,) = self.cards()
        self.assertEqual(card.payload["episode"], f"nightly_full_gate_red.{COMMIT[:12]}")
        self.assertIn("test_deploy, test_worker", card.payload["why_now"])
        self.assertIn(str(nightly_gate.verdict_path(self.state_root, COMMIT)), card.payload["why_now"])
        self.service.notifier.notify.assert_called_once()
        (event,) = self.events()
        self.assertEqual((event["passed"], event["outcome"], event["failed_modules"]),
                         (False, "failed", ["test_deploy", "test_worker"]))
        # Complete red results are retained and never rerun on a later day.
        self.assertIsNone(self.tick(day=1))
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(len(self.cards()), 1)
        self.service.notifier.notify.assert_called_once()
        self.assertEqual(self.state()["paged_commits"], [COMMIT])

    def test_a_gate_that_does_not_complete_is_recorded_and_paged(self):
        self.outcome = RuntimeError("flyctl deploy failed")
        self.assertEqual(self.tick()["status"], "started")
        (event,) = self.events()
        self.assertEqual((event["passed"], event["outcome"]), (False, "error"))
        self.assertIn("flyctl deploy failed", event["error"])
        (card,) = self.cards()
        self.assertIn("did not complete", card.payload["why_now"])
        # The card names the one safe recovery and offers to approve it.
        self.assertEqual(card.payload["options"], ["acknowledge", "approve_action"])
        action = card.payload["recovery_action"]
        self.assertEqual((action["name"], action["args"]), ("nightly_gate.rerun", {"commit": COMMIT}))
        self.assertNotIn("cursor", self.state())
        effect = nightly_gate.rerun_action(self.service, action["args"])
        self.assertEqual(effect, {"status": "rerun_scheduled", "commit": COMMIT})
        self.assertEqual((self.state()["day"], self.state()["status"], self.state()["paged_commits"]),
                         (None, "rerun_requested", []))
        # The next tick of the same day runs the gate again; nothing ran at approval.
        self.assertEqual(self.gate_calls, [COMMIT])
        self.outcome = receipt(True)
        self.assertEqual(self.tick(minute=6)["status"], "started")
        self.assertEqual(self.gate_calls, [COMMIT, COMMIT])
        with self.assertRaises(ValueError):
            nightly_gate.rerun_action(self.service, {"commit": "f" * 40})

    def test_a_red_gate_says_no_automatic_action_is_safe(self):
        self.outcome = receipt(False, failed=["test_deploy"])
        self.tick()
        (card,) = self.cards()
        self.assertEqual(card.payload["options"], ["acknowledge"])
        self.assertIsNone(card.payload["recovery_action"])
        self.assertIn("code fix", card.payload["no_action_reason"])

    def test_a_busy_candidate_gate_lock_defers_to_the_next_tick(self):
        self.outcome = FlyGateUnavailable("another continuous-deploy transaction owns the deploy lock")
        self.assertEqual(self.tick()["status"], "started")
        self.assertEqual(self.state()["status"], "deferred")
        self.assertEqual(self.events(), [])
        self.outcome = receipt(True)
        self.assertEqual(self.tick(minute=6)["status"], "started")
        self.assertEqual(self.gate_calls, [COMMIT, COMMIT])
        self.assertEqual(len(self.events()), 1)

    def test_a_running_gate_is_not_started_twice(self):
        started = []
        self.assertEqual(nightly_gate.maybe_run(
            self.service, now=DAY_START + 9 * 3600, gate=self.gate, fetch=self.fetch,
            start=started.append)["status"], "started")
        nightly_gate.state_path(self.state_root).write_text("{}")  # as if the day marker were lost
        self.assertEqual(nightly_gate.maybe_run(
            self.service, now=DAY_START + 9 * 3600, gate=self.gate, fetch=self.fetch,
            start=started.append)["status"], "running")
        self.assertEqual(len(started), 1)
        started[0]()
        self.assertEqual(self.gate_calls, [COMMIT])

    def test_no_registered_clone_defers(self):
        (self.state_root / "repositories.json").write_text(json.dumps({"version": 1, "repositories": {}}))
        self.assertEqual(self.tick()["status"], "no_clone")
        self.assertEqual(self.fetch_calls, [])

    def test_a_failed_fetch_defers(self):
        def fetch(root):
            raise OSError("no network")
        result = nightly_gate.maybe_run(self.service, now=DAY_START + 9 * 3600, gate=self.gate,
                                        fetch=fetch, start=lambda work: work())
        self.assertEqual(result["status"], "fetch_failed")
        self.assertIn("no network", result["reason"])

    def test_first_bad_card_is_raised_once_and_a_green_tip_withdraws_it(self):
        from agentos.system_health import answered
        bisect = {"good": "a" * 40, "tip": COMMIT, "failing_modules": ["test_native"],
                  "candidates": [COMMIT], "steps": 2}
        state = {"paged_commits": ["b" * 40]}
        clone = self.state_root / "repositories" / "1"
        nightly_gate._report_first_bad(self.service, state, clone, bisect)
        nightly_gate._report_first_bad(self.service, state, clone, bisect)
        (card,) = self.cards()
        self.assertEqual(card.payload["episode"], f"nightly_full_gate_first_bad.{COMMIT[:12]}")
        self.assertIn("test_native", card.payload["why_now"])
        self.assertEqual(card.payload["options"], ["acknowledge"])
        self.service.notifier.notify.assert_called_once()
        self.assertEqual(state["paged_first_bad"], [COMMIT])
        nightly_gate._withdraw_pages(self.service, state)
        self.assertTrue(answered(self.graph, card))
        self.assertEqual((state["paged_commits"], state["paged_first_bad"]), ([], []))

    def test_a_service_without_a_state_root_is_ignored(self):
        self.assertIsNone(nightly_gate.maybe_run(object(), gate=self.gate, fetch=self.fetch))


class MainAdvanceTest(unittest.TestCase):
    """Real first-parent histories; no database, network, or gate processes."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.clone = self.root / "clone"
        self.clone.mkdir()
        self.state_root = self.root / "state"
        self.git("init", "--quiet", "--initial-branch=main")
        self.tree = self.git("mktree", input="")
        self.initial = self.commit("initial", parents=[])
        self.hour, self.used, self.ceiling = 9, 0.0, 600
        self.calls, self.outcomes = [], {}
        self.verdict_changes = {}
        self.after_gate = lambda commit: None
        self.service = SimpleNamespace(
            state_root=self.state_root, graph=mock.Mock(),
            remote_transport=SimpleNamespace(fly=SimpleNamespace(
                ledger=SimpleNamespace(used_minutes=lambda: self.used))))
        store = mock.Mock()
        store.get_int.side_effect = lambda key: self.hour if key == nightly_gate.HOUR_KEY else self.ceiling
        self.enterContext(mock.patch.object(policy, "PolicyStore", return_value=store))
        self.enterContext(mock.patch.object(nightly_gate, "own_clone_root", return_value=self.clone))
        self.page = self.enterContext(mock.patch.object(nightly_gate, "_page"))
        self.pager = self.enterContext(mock.patch("agentos.system_health.page_condition"))

    def git(self, *args, input=None):
        environment = {**os.environ, "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                       "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}
        return subprocess.run(["git", "-C", str(self.clone), *args], input=input,
                              env=environment, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, label, *, parents=None, main=True, tree=None):
        parents = [self.git("rev-parse", "main")] if parents is None else parents
        options = [option for parent in parents for option in ("-p", parent)]
        commit = self.git("commit-tree", tree or self.tree, *options, "-m", label)
        if main:
            self.git("update-ref", "refs/heads/main", commit)
        return commit

    def gate(self, state_root, root, commit):
        self.assertEqual((state_root, root), (self.state_root, self.clone))
        self.calls.append(commit)
        outcome = self.outcomes.get(commit, receipt(True))
        if isinstance(outcome, BaseException):
            raise outcome
        result = persist_receipt(state_root, commit, outcome, verdict_changes=self.verdict_changes)
        self.after_gate(commit)
        return result

    def tick(self, *, start=None, fetch=None):
        return nightly_gate.maybe_run(
            self.service, now=DAY_START, gate=self.gate,
            fetch=fetch or (lambda root: self.git("rev-parse", "main")),
            start=start or (lambda work: work()))

    def state(self):
        return nightly_gate._load_state(nightly_gate.state_path(self.state_root))

    def save(self, state):
        nightly_gate._save_state(nightly_gate.state_path(self.state_root), state)

    def events(self, kind=nightly_gate.EVENT_KIND):
        return [call.args[1] for call in self.service.graph.put_node.call_args_list
                if call.args[1].get("kind") == kind]

    def first_bad_pages(self):
        return [call for call in self.pager.call_args_list
                if call.args[1].startswith(nightly_gate.FIRST_BAD_PREFIX) and not call.kwargs.get("cleared")]

    def history(self, count=9, bad_from=6, failed=("test_native",)):
        """Green bootstrap, then ``count`` commits; ``broken.py`` lands at ``bad_from`` and fails ``failed``."""
        self.tick()
        blob = self.git("hash-object", "-w", "--stdin", input="broken\n")
        broken = self.git("mktree", input=f"100644 blob {blob}\tbroken.py\n")
        commits = []
        for number in range(1, count + 1):
            commits.append(self.commit(f"c{number}", tree=broken if number >= bad_from else None))
            if number >= bad_from:
                self.outcomes[commits[-1]] = receipt(False, failed=list(failed))
        return commits

    def drain(self, limit=12):
        for _ in range(limit):
            if self.tick() is None:
                return
        self.fail("the nightly gate did not settle")

    def test_bootstrap_at_observed_tip_ignores_legacy_day_and_old_history(self):
        self.commit("old")
        tip = self.commit("bootstrap")
        self.save({"day": time.strftime("%Y-%m-%d", time.gmtime(DAY_START)), "commit": self.initial})
        self.assertEqual(self.tick(), {"status": "started", "commit": tip})
        self.assertEqual(self.calls, [tip])
        self.assertEqual((self.state()["bootstrap_commit"], self.state()["last_green"]), (tip, tip))
        self.assertIsNone(self.tick())
        self.assertEqual(self.calls, [tip])

    def test_green_tip_covers_the_skipped_first_parent_commits(self):
        self.tick()
        side1 = self.commit("feature one", parents=[self.initial], main=False)
        merge1 = self.commit("merge one", parents=[self.initial, side1])
        side2 = self.commit("feature two", parents=[merge1], main=False)
        merge2 = self.commit("merge two", parents=[merge1, side2])
        direct = self.commit("direct")
        merge3 = self.commit("merge three", parents=[direct, side1])
        # State is the only progress record needed by a fresh service instance.
        self.service = SimpleNamespace(**vars(self.service))
        self.assertEqual(self.tick(), {"status": "started", "commit": merge3})
        self.assertEqual(self.calls, [self.initial, merge3])
        self.assertEqual((self.state()["cursor"], self.state()["last_green"]), (merge3, merge3))
        event = self.events()[-1]
        self.assertEqual((event["role"], event["passed"], event["skipped_count"], event["skipped_commits"]),
                         ("tip", True, 3, [merge1, merge2, direct]))
        self.assertIsNone(self.tick())
        self.assertNotIn(side1, self.calls)
        self.assertNotIn(side2, self.calls)
        self.page.assert_not_called()

    def test_red_right_after_green_is_the_first_bad_commit_without_a_bisection(self):
        self.tick()
        red = self.commit("red")
        self.outcomes[red] = receipt(False, failed=["test_native"])
        self.tick()
        self.assertEqual(self.calls, [self.initial, red])
        self.assertEqual((self.state()["cursor"], self.state()["last_green"]), (red, self.initial))
        self.assertNotIn("bisect", self.state())
        persisted = nightly_gate._completed_receipt(self.state_root, red)
        self.assertEqual(persisted["binding"]["head_commit"], red)
        verdict = nightly_gate._load_state(nightly_gate.verdict_path(self.state_root, red))
        self.assertEqual(verdict["shard_status"][1]["status"], "FAIL:fly")
        (event,) = self.events(nightly_gate.FIRST_BAD_EVENT_KIND)
        self.assertEqual((event["commit"], event["good"], event["failing_modules"], event["bisect_steps"]),
                         (red, self.initial, ["test_native"], 0))
        # One card names the commit; no separate tip card repeats it.
        self.assertEqual(len(self.first_bad_pages()), 1)
        self.page.assert_not_called()
        self.assertIsNone(self.tick())
        self.assertEqual(len(self.first_bad_pages()), 1)

    def test_red_tip_pages_once_and_starts_a_durable_bisection(self):
        commits = self.history()
        self.assertEqual(self.tick(), {"status": "started", "commit": commits[-1]})
        self.assertEqual(self.calls, [self.initial, commits[-1]])
        bisect = self.state()["bisect"]
        self.assertEqual((bisect["good"], bisect["bad"], bisect["tip"], bisect["failing_modules"]),
                         (self.initial, commits[-1], commits[-1], ["test_native"]))
        self.assertEqual(bisect["candidates"], commits)
        self.assertEqual((self.state()["cursor"], self.state()["last_green"]), (commits[-1], self.initial))
        self.page.assert_called_once()
        self.assertEqual(self.page.call_args.args[1], commits[-1])
        self.assertEqual(self.first_bad_pages(), [])

    def test_bisection_finds_the_first_bad_commit_in_log2_gates(self):
        commits = self.history()
        self.drain()
        # c9 is the tip; then midpoints c4 (good), c6 (bad), c5 (good).
        midpoints = self.calls[2:]
        self.assertEqual(midpoints, [commits[3], commits[5], commits[4]])
        self.assertLessEqual(len(midpoints), math.ceil(math.log2(len(commits))))
        self.assertNotIn("bisect", self.state())
        self.assertEqual((self.state()["status"], self.state()["commit"]), ("first_bad_found", commits[5]))
        self.assertEqual((self.state()["cursor"], self.state()["last_green"]), (commits[-1], self.initial))
        self.assertEqual([event["role"] for event in self.events()], ["tip", "tip", "bisect", "bisect", "bisect"])
        (event,) = self.events(nightly_gate.FIRST_BAD_EVENT_KIND)
        self.assertEqual((event["commit"], event["good"], event["tip"], event["failing_modules"]),
                         (commits[5], commits[4], commits[-1], ["test_native"]))
        self.assertEqual((event["changed_paths"], event["changed_path_count"], event["bisect_steps"]),
                         (["broken.py"], 1, 3))
        (page,) = self.first_bad_pages()
        self.assertEqual(page.args[1], f"nightly_full_gate_first_bad.{commits[5][:12]}")
        self.assertIn("broken.py", page.kwargs["message"])
        # Later commits kept the file as c6 wrote it, so undoing c6 applies cleanly.
        self.assertTrue(event["revert_applies"])
        self.assertIn("gated automatic revert", page.kwargs["message"])
        # The commit is handed to the automatic revert, which a later tick tries once.
        from agentos import main_auto_revert
        pending = main_auto_revert._load(main_auto_revert.state_path(self.state_root))["pending"]
        self.assertEqual((pending["commit"], pending["tip"], pending["failing_modules"], pending["revert_applies"]),
                         (commits[5], commits[-1], ["test_native"], True))
        self.assertIn("test_native", page.kwargs["message"])
        # Midpoints never page; the red tip paged once.
        self.page.assert_called_once()

    def test_a_revert_that_conflicts_with_later_commits_is_recorded_as_such(self):
        bad = self.commit("adds broken", tree=self.git("mktree", input="100644 blob {}\tbroken.py\n".format(
            self.git("hash-object", "-w", "--stdin", input="broken\n"))))
        later = self.commit("edits broken", tree=self.git("mktree", input="100644 blob {}\tbroken.py\n".format(
            self.git("hash-object", "-w", "--stdin", input="broken\nand edited\n"))))
        self.assertFalse(nightly_gate._revert_applies(self.clone, bad, later))
        self.assertTrue(nightly_gate._revert_applies(self.clone, later, later))
        self.assertIsNone(nightly_gate._revert_applies(self.clone, "f" * 40, later))

    def test_a_midpoint_red_only_for_another_module_counts_as_good(self):
        commits = self.history()
        self.outcomes[commits[3]] = receipt(False, failed=["test_unrelated"])
        self.drain()
        self.assertEqual(self.calls[2:], [commits[3], commits[5], commits[4]])
        (event,) = self.events(nightly_gate.FIRST_BAD_EVENT_KIND)
        self.assertEqual(event["commit"], commits[5])
        self.page.assert_called_once()

    def test_a_tip_with_a_new_module_bisects_only_that_module_from_the_red_cursor(self):
        self.tick()
        first = self.commit("breaks native")
        self.outcomes[first] = receipt(False, failed=["test_native"])
        self.tick()
        still = self.commit("still breaks native")
        both = self.commit("also breaks another")
        self.outcomes[still] = receipt(False, failed=["test_native"])
        self.outcomes[both] = receipt(False, failed=["tests.test_native", "test_new"])
        self.tick()
        bisect = self.state()["bisect"]
        self.assertEqual((bisect["good"], bisect["failing_modules"], bisect["candidates"]),
                         (first, ["test_new"], [still, both]))
        self.drain()
        self.assertEqual(self.calls, [self.initial, first, both, still])
        self.assertEqual([(event["commit"], event["failing_modules"])
                          for event in self.events(nightly_gate.FIRST_BAD_EVENT_KIND)],
                         [(first, ["test_native"]), (both, ["test_new"])])

    def test_a_tip_red_only_for_known_modules_pages_without_a_bisection(self):
        self.tick()
        first = self.commit("breaks native")
        self.outcomes[first] = receipt(False, failed=["test_native"])
        self.tick()
        later = self.commit("still red")
        self.outcomes[later] = receipt(False, failed=["test_native"])
        self.tick()
        self.assertNotIn("bisect", self.state())
        self.assertEqual([call.args[1] for call in self.page.call_args_list], [later])
        self.assertEqual(len(self.first_bad_pages()), 1)

    def test_restart_mid_bisection_recovers_the_recorded_midpoint_without_rerunning_it(self):
        commits = self.history()
        self.tick()
        # The midpoint gate saved its receipt, then the process died before settling it.
        persist_receipt(self.state_root, commits[3], receipt(True))
        self.save({**self.state(), "status": "started", "commit": commits[3]})
        self.service = SimpleNamespace(**vars(self.service))
        self.tick()
        # The recovered midpoint costs no gate; the same tick gates the next one.
        self.assertEqual(self.calls, [self.initial, commits[-1], commits[5]])
        self.assertEqual(self.state()["bisect"]["candidates"], [commits[4], commits[5]])
        self.drain()
        self.assertEqual(self.calls, [self.initial, commits[-1], commits[5], commits[4]])
        self.assertEqual(self.events(nightly_gate.FIRST_BAD_EVENT_KIND)[0]["commit"], commits[5])

    def test_recovered_receipts_settle_several_steps_and_disable_is_rechecked_between_them(self):
        commits = self.history()
        for commit in (commits[-1], commits[3]):
            persist_receipt(self.state_root, commit, self.outcomes.get(commit, receipt(True)))
        with mock.patch.object(nightly_gate, "configured_hour", side_effect=[9, 9, 9, -1]):
            self.tick()
        self.assertEqual(self.calls, [self.initial])
        self.assertEqual(self.state()["bisect"]["candidates"], commits[4:])
        self.assertEqual((self.state()["status"], self.state()["commit"]), ("disabled", commits[5]))
        self.tick()
        self.assertEqual(self.calls, [self.initial, commits[5]])

    def test_main_advance_waits_for_the_bisection_and_a_green_tip_clears_the_cards(self):
        commits = self.history()
        self.tick()
        newer = self.commit("newer, still red")
        self.outcomes[newer] = receipt(False, failed=["test_native"])
        for _ in range(6):
            if "bisect" not in self.state():
                break
            self.tick()
        self.assertEqual(self.calls[2:], [commits[3], commits[5], commits[4]])
        self.tick()
        self.assertEqual(self.calls[-1], newer)
        self.assertNotIn("bisect", self.state())
        self.assertEqual([call.args[1] for call in self.page.call_args_list], [commits[-1], newer])
        fixed = self.commit("fix")
        self.tick()
        self.assertEqual(self.calls[-1], fixed)
        cleared = [call.args[1] for call in self.pager.call_args_list if call.kwargs.get("cleared")]
        self.assertEqual(sorted(cleared), sorted([f"nightly_full_gate_red.{commits[-1][:12]}",
                                                  f"nightly_full_gate_red.{newer[:12]}",
                                                  f"nightly_full_gate_first_bad.{commits[5][:12]}"]))
        self.assertEqual((self.state()["paged_commits"], self.state()["paged_first_bad"]), ([], []))
        self.assertEqual(self.state()["last_green"], fixed)
        self.assertIsNone(self.tick())

    def test_bisection_midpoint_keeps_every_deferral_and_retry_rule(self):
        commits = self.history()
        self.tick()
        saved, midpoint = self.state()["bisect"], commits[3]

        def held(reason):
            self.assertEqual(self.tick(), {"status": "started", "commit": midpoint})
            self.assertEqual(self.state()["bisect"], saved)
            self.assertEqual((self.state()["commit"], self.state().get("reason")), (midpoint, reason))
        self.service._merge_locks = {"repo": SimpleNamespace(_depth=1)}
        held("merges_waiting")
        self.service._merge_locks = {}
        self.release_state(self.initial, release_pin={"commit": commits[-1], "since": time.time()})
        held("release_pending")
        self.release_state(commits[-1])
        self.used = 450.0
        self.tick()
        self.assertEqual((self.state()["status"], self.state()["bisect"]), ("budget_short", saved))
        self.used = 0.0
        self.assertEqual(self.calls, [self.initial, commits[-1]])
        self.outcomes[midpoint] = FlyGateUnavailable("busy")
        held("busy")
        self.outcomes[midpoint] = RuntimeError("interrupted transport")
        self.tick()
        self.assertEqual((self.state()["status"], self.state()["bisect"]), ("error", saved))
        self.outcomes[midpoint] = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.assertEqual(self.state()["bisect"], saved)
        # The incomplete midpoint paged once, as an error, not as a red result.
        self.assertEqual([call.args[1] for call in self.page.call_args_list], [commits[-1], midpoint])
        self.assertIn("interrupted transport", self.page.call_args.args[5])
        del self.outcomes[midpoint]
        self.tick()
        self.assertEqual(self.calls[-1], midpoint)
        self.assertEqual(self.state()["bisect"]["candidates"], commits[4:])

    def test_a_malformed_bisection_state_is_dropped_and_the_tip_is_gated(self):
        self.tick()
        tip = self.commit("tip")
        self.save({**self.state(), "bisect": {"candidates": "not a list"}})
        self.assertEqual(self.tick(), {"status": "started", "commit": tip})
        self.assertNotIn("bisect", self.state())
        self.assertEqual(self.calls, [self.initial, tip])

    def test_complete_red_advances_cursor_but_retains_previous_green(self):
        self.tick()
        red = self.commit("red")
        self.outcomes[red] = receipt(False, failed=["test_native"])
        self.tick()
        self.assertEqual((self.state()["cursor"], self.state()["last_green"]), (red, self.initial))
        self.assertIsNone(self.tick())

    def test_restart_recovers_tip_receipt_saved_before_cursor_and_never_reruns_it(self):
        self.tick()
        self.commit("skipped")
        recovered = self.commit("completed before crash")
        persist_receipt(self.state_root, recovered, receipt(True))
        self.save({**self.state(), "status": "started", "commit": recovered})
        self.tick()
        self.assertEqual(self.calls, [self.initial])
        self.assertEqual((self.state()["cursor"], self.state()["last_green"]), (recovered, recovered))

    def test_restart_recovers_completed_bootstrap_without_spending_budget(self):
        self.save({"bootstrap_commit": self.initial, "commit": self.initial, "status": "started"})
        persist_receipt(self.state_root, self.initial, receipt(True))
        self.used = self.ceiling
        self.tick()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.state()["last_green"], self.initial)

    def test_interruption_before_receipt_retries_and_then_gates_the_newest_tip(self):
        self.outcomes[self.initial] = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.assertNotIn("cursor", self.state())
        pending = self.commit("advance while stopped")
        self.outcomes.clear()
        self.tick()
        self.assertEqual(self.calls, [self.initial, pending])
        self.assertEqual(self.state()["cursor"], pending)

    def test_interruption_after_receipt_recovers_without_duplicate_execution(self):
        def interrupt(commit):
            raise KeyboardInterrupt()
        self.after_gate = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.assertNotIn("cursor", self.state())
        self.after_gate = lambda commit: None
        self.tick()
        self.assertEqual(self.calls, [self.initial])
        self.assertEqual(self.state()["cursor"], self.initial)

    def test_incomplete_wedged_or_blocked_diagnostics_retry_without_passing(self):
        cases = [
            {"complete": False}, {"infrastructure_blockers": [{"reason": "budget"}]},
            {"fly_reconciliation_complete": False}, {"wedged_modules": ["test_native"]},
            {"shard_status": []},
            {"shard_status": [{"modules": ["test_native"], "status": "BLOCKED:fly"}]},
            {"passed": False}, {"failed_modules": ["test_native"]},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                self.verdict_changes = changes
                self.tick()
                self.assertNotIn("cursor", self.state())
                self.assertNotIn("last_green", self.state())
                event = self.service.graph.put_node.call_args.args[1]
                self.assertEqual((event["passed"], event["outcome"]), (False, "error"))
        self.verdict_changes = {}
        self.tick()
        self.assertEqual(len(self.calls), len(cases) + 1)
        self.assertEqual(self.state()["last_green"], self.initial)

    def test_unbound_focused_or_stale_receipts_cannot_skip_pending_commit(self):
        for alteration in ("commit", "scope", "digest", "malformed", "exit_code"):
            with self.subTest(alteration=alteration):
                persisted = persist_receipt(self.state_root, self.initial, receipt(True))
                if alteration == "commit":
                    persisted["binding"]["head_commit"] = "f" * 40
                elif alteration == "scope":
                    persisted["result"]["gate_scope"] = {"kind": "focused"}
                elif alteration == "digest":
                    persisted["diagnostics_binding"]["verdict_digest"] = "stale"
                elif alteration == "exit_code":
                    persisted["result"]["exit_code"] = 75
                else:
                    persisted["result"] = ["invalid"]
                path = nightly_gate.verdict_path(self.state_root, self.initial).with_name(f"{self.initial}.json")
                path.write_text(json.dumps(persisted))
                self.assertIsNone(nightly_gate._completed_receipt(self.state_root, self.initial))
        self.tick()
        self.assertEqual(self.calls, [self.initial])

    def test_disable_preserves_the_cursor_and_reenable_gates_the_newest_tip(self):
        self.tick()
        self.commit("pending")
        self.hour = -1
        self.assertIsNone(self.tick())
        self.assertEqual(self.state()["cursor"], self.initial)
        latest = self.commit("another pending")
        self.hour = 9
        self.tick()
        self.assertEqual(self.calls, [self.initial, latest])

    def test_a_short_budget_keeps_the_tip_for_a_later_tick(self):
        self.tick()
        tip = self.commit("tip")
        self.used = 450.0
        self.tick()
        self.assertEqual((self.state()["status"], self.state()["commit"], self.state()["cursor"]),
                         ("budget_short", tip, self.initial))
        self.used = 0.0
        self.tick()
        self.assertEqual(self.calls, [self.initial, tip])

    def test_waiting_merges_defer_diagnostics_without_losing_the_commit(self):
        from agentos import service as service_module
        held = SimpleNamespace(_depth=1)
        self.service._merge_locks = {"repo": held}
        self.tick()
        self.assertEqual(self.calls, [])
        self.assertEqual((self.state()["status"], self.state()["reason"]), ("deferred", "merges_waiting"))
        self.assertNotIn("cursor", self.state())
        held._depth = 0
        with service_module._CEREMONY_RESUME_LOCK:
            service_module._CEREMONY_RESUMES_IN_FLIGHT.add("episode-queued")
        try:
            self.tick()
            self.assertEqual(self.calls, [])
        finally:
            with service_module._CEREMONY_RESUME_LOCK:
                service_module._CEREMONY_RESUMES_IN_FLIGHT.discard("episode-queued")
        self.tick()
        self.assertEqual(self.calls, [self.initial])
        self.assertEqual(self.state()["cursor"], self.initial)

    def release_state(self, deployed, **fields):
        """The driver's continuous-deploy.json, as the core release writes it."""
        self.state_root.mkdir(parents=True, exist_ok=True)
        (self.state_root / "continuous-deploy.json").write_text(json.dumps(
            {"deployed_commit": deployed, "fly_core": {"deployed_commit": deployed}, **fields}))

    def test_pending_release_defers_diagnostics_without_moving_the_cursor(self):
        self.tick()
        pending = self.commit("passed release candidate")
        cases = {"release_pin": {"release_pin": {"commit": pending, "since": time.time()}},
                 "gated_candidate": {"idle_hold": {"commit": pending, "deployed": self.initial,
                                                   "since": time.time(), "gated_commit": pending}}}
        for label, fields in cases.items():
            with self.subTest(label):
                self.release_state(self.initial, **fields)
                self.assertEqual(self.tick(), {"status": "started", "commit": pending})
                self.assertEqual(self.calls, [self.initial])
                self.assertEqual((self.state()["status"], self.state()["reason"], self.state()["commit"]),
                                 ("deferred", "release_pending", pending))
                self.assertEqual(self.state()["cursor"], self.initial)
        # Released, stale or already-contained release state never holds diagnostics:
        # ancestry decides, so an older gated commit than the deployed one is not pending.
        self.release_state(pending, idle_hold={"gated_commit": self.initial},
                           release_pin={"commit": pending, "since": time.time()})
        self.tick()
        self.assertEqual(self.calls, [self.initial, pending])
        latest = self.commit("next")
        self.release_state(self.initial, release_pin={"commit": latest, "since": time.time() - 7 * 3600})
        self.tick()
        self.assertEqual(self.calls, [self.initial, pending, latest])

    def test_pending_release_still_recovers_completed_receipts_and_merges_defer_first(self):
        self.tick()
        recovered = self.commit("completed before restart")
        persist_receipt(self.state_root, recovered, receipt(True))
        self.release_state(self.initial, release_pin={"commit": recovered, "since": time.time()})
        self.tick()
        self.assertEqual(self.calls, [self.initial])
        self.assertEqual(self.state()["cursor"], recovered)
        pending = self.commit("pending")
        self.release_state(self.initial, release_pin={"commit": pending, "since": time.time()})
        self.service._merge_locks = {"repo": SimpleNamespace(_depth=1)}
        self.tick()
        self.assertEqual(self.state()["reason"], "merges_waiting")
        self.service._merge_locks = {}
        self.tick()
        self.assertEqual(self.state()["reason"], "release_pending")
        self.release_state(pending)
        self.tick()
        self.assertEqual(self.calls, [self.initial, pending])
        self.assertEqual(self.state()["cursor"], pending)

    def test_gate_lock_contention_and_exception_leave_the_tip_pending(self):
        for error in (FlyGateUnavailable("busy"), RuntimeError("interrupted transport")):
            self.outcomes[self.initial] = error
            self.tick()
            self.assertNotIn("cursor", self.state())
            self.assertNotIn("last_green", self.state())
        self.outcomes.clear()
        self.tick()
        self.assertEqual(self.calls, [self.initial] * 3)
        self.assertEqual(self.state()["cursor"], self.initial)

    def test_running_worker_and_cross_process_lease_do_not_duplicate_checks(self):
        workers = []
        self.tick(start=workers.append)
        self.assertEqual(self.tick()["status"], "running")
        self.assertEqual(len(workers), 1)
        self.assertEqual(self.calls, [])
        # Simulate a second scheduler process with independent in-memory state.
        key = str(self.state_root.resolve())
        nightly_gate._release(key)
        self.assertEqual(self.tick()["status"], "running")
        workers.pop()()
        self.assertEqual(self.calls, [self.initial])
        self.assertIsNone(self.tick())

    def test_worker_start_failure_preserves_bootstrap_for_retry(self):
        def fail_start(work):
            raise RuntimeError("thread start refused")
        with self.assertRaisesRegex(RuntimeError, "thread start refused"):
            self.tick(start=fail_start)
        self.assertNotIn("cursor", self.state())
        self.tick()
        self.assertEqual(self.calls, [self.initial])

    def test_fetch_failure_does_not_spend_the_tick_or_lose_cursor(self):
        self.tick()
        pending = self.commit("pending")
        def fail_fetch(root):
            raise OSError("offline")
        self.assertEqual(self.tick(fetch=fail_fetch)["status"], "fetch_failed")
        self.assertEqual(self.state()["cursor"], self.initial)
        self.tick()
        self.assertEqual(self.calls, [self.initial, pending])

    def test_rewritten_history_or_second_parent_cursor_is_not_silently_skipped(self):
        self.tick()
        alternate = self.commit("alternate root", parents=[], main=False)
        self.commit("cursor only on second parent", parents=[alternate, self.initial])
        self.assertEqual(self.tick()["status"], "fetch_failed")
        self.assertEqual(self.calls, [self.initial])
        self.assertEqual(self.state()["cursor"], self.initial)
        self.assertEqual(self.state()["last_green"], self.initial)


class HousekeepingWiringTest(unittest.TestCase):
    def test_server_housekeeping_decides_the_nightly_gate_and_survives_its_failure(self):
        from agentos import server
        service = object()
        with mock.patch.object(server, "database_cost_check"), \
                mock.patch.object(server, "nightly_full_gate") as nightly, \
                mock.patch.object(server, "reclaim_settled_redelivery_worktrees"), \
                mock.patch.object(server, "fly_housekeeping", return_value={"stopped": []}) as fly:
            self.assertEqual(server._housekeeping(service), {"stopped": []})
            nightly.assert_called_once_with(service)
            nightly.side_effect = RuntimeError("fixture failure")
            with mock.patch("traceback.print_exc"):
                self.assertEqual(server._housekeeping(service), {"stopped": []})
            self.assertEqual(fly.call_count, 2)

    def test_server_housekeeping_reclaims_redelivery_worktrees_and_survives_its_failure(self):
        from agentos import server
        service = object()
        with mock.patch.object(server, "database_cost_check"), \
                mock.patch.object(server, "nightly_full_gate"), \
                mock.patch.object(server, "reclaim_settled_redelivery_worktrees") as reclaim, \
                mock.patch.object(server, "fly_housekeeping", return_value={"stopped": []}) as fly:
            self.assertEqual(server._housekeeping(service), {"stopped": []})
            reclaim.assert_called_once_with(service)
            reclaim.side_effect = RuntimeError("fixture failure")
            with mock.patch("traceback.print_exc") as printed:
                self.assertEqual(server._housekeeping(service), {"stopped": []})
            printed.assert_called_once_with()
            self.assertEqual(reclaim.call_count, 2)
            self.assertEqual([call.args for call in fly.call_args_list], [(service,), (service,)])


class RealGateBindingTest(unittest.TestCase):
    def test_run_full_gate_asks_the_deployer_for_the_full_suite_diagnostics(self):
        from pathlib import Path
        with mock.patch("agentos.deploy.Deployer") as deployer:
            deployer.return_value.evaluate_candidate_gate.return_value = {"result": {"passed": True}}
            result = nightly_gate.run_full_gate(Path("/state"), Path("/clone"), COMMIT)
        self.assertEqual(result, {"result": {"passed": True}})
        config = deployer.call_args.args[0]
        self.assertEqual((config.repo, config.state_root), (Path("/clone"), Path("/state")))
        deployer.return_value.evaluate_candidate_gate.assert_called_once_with(COMMIT, full_suite=True)


if __name__ == "__main__":
    unittest.main()
