"""Automatic revert of the nightly bisection's first bad main commit.

Real Git histories with a bare origin; the gate, the pager, the Fly budget
and the graph are seams. No database, network, or gate processes.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from agentos import main_auto_revert as auto, nightly_gate, policy
from agentos.deploy import FlyGateUnavailable

ENV = {"GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
       "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}


def green(commit):
    return {"binding": {"head_commit": commit}, "result": {"passed": True}}


class Remote:
    """GitHubDraftRemote's push seam over a local bare origin."""

    def __init__(self, root):
        self.repository_root = root

    def _git(self, *args):
        return subprocess.run(["git", "-C", str(self.repository_root), *args], check=True,
                              capture_output=True, text=True).stdout

    def _remote_ref(self, ref, *, required=False):
        return self._git("ls-remote", "origin", ref).split()[0]


class AutoRevertTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.origin, self.clone, self.state_root = base / "origin.git", base / "clone", base / "state"
        subprocess.run(["git", "init", "--quiet", "--bare", "--initial-branch=main", str(self.origin)], check=True)
        subprocess.run(["git", "init", "--quiet", "--initial-branch=main", str(self.clone)], check=True)
        self.git("remote", "add", "origin", str(self.origin))
        self.write("app.py", "good\n")
        self.good = self.commit("good")
        self.write("app.py", "broken\n")
        self.bad = self.commit("breaks app")
        self.write("other.py", "later\n")
        self.tip = self.commit("adds other")
        self.git("push", "--quiet", "origin", "main")
        self.automerge, self.used, self.ceiling = True, 0.0, 600
        grants = SimpleNamespace(automatic=lambda slug: {"repos": [slug]} if self.automerge else None)
        self.service = SimpleNamespace(
            state_root=self.state_root, graph=mock.Mock(), merge_grants=grants,
            remote_factory=Remote,
            remote_transport=SimpleNamespace(fly=SimpleNamespace(
                ledger=SimpleNamespace(used_minutes=lambda: self.used))))
        store = mock.Mock()
        store.get_int.side_effect = lambda key: 9 if key == nightly_gate.HOUR_KEY else self.ceiling
        self.enterContext(mock.patch.object(policy, "PolicyStore", return_value=store))
        self.enterContext(mock.patch.object(nightly_gate, "own_clone_root", return_value=self.clone))
        self.pager = self.enterContext(mock.patch("agentos.system_health.page_condition"))
        self.gates, self.confirms, self.repeats = [], [], ["test_app"]

    def git(self, *args, input=None):
        return subprocess.run(["git", "-C", str(self.clone), *args], input=input, env={**os.environ, **ENV},
                              check=True, capture_output=True, text=True).stdout.strip()

    def write(self, name, text):
        (self.clone / name).write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", message)
        return self.git("rev-parse", "HEAD")

    def origin_main(self):
        return subprocess.run(["git", "-C", str(self.origin), "rev-parse", "main"], check=True,
                              capture_output=True, text=True).stdout.strip()

    def gate(self, outcome=green):
        def run(state_root, root, revert, base, failing):
            if revert == self.git("ls-remote", "origin", "refs/heads/main").split()[0]:
                # The confirming run at main's tip: the failure repeats unless told otherwise.
                self.confirms.append((revert, base, list(failing)))
                if isinstance(outcome, BaseException):
                    raise outcome
                return {"binding": {"head_commit": revert},
                        "result": {"passed": not self.repeats, "failed_modules": list(self.repeats)}}
            self.gates.append((revert, base, list(failing)))
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome(revert)
        return run

    def request(self, commit=None, paths=("app.py",)):
        return auto.request(self.state_root, commit or self.bad, tip=self.tip, failing_modules=["test_app"],
                            changed_paths=list(paths), revert_applies=True)

    def tick(self, gate=None, now=None):
        attempt = lambda service, pending: auto.attempt_revert(service, pending, gate=gate or self.gate())
        return auto.maybe_run(self.service, now=now, attempt=attempt, start=lambda work: work())

    def state(self):
        return auto._load(auto.state_path(self.state_root))

    def events(self):
        return [call.args[1] for call in self.service.graph.put_node.call_args_list]

    def test_a_green_revert_is_pushed_onto_main_with_a_lease(self):
        self.assertTrue(self.request())
        self.assertFalse(self.request())  # one attempt per commit
        self.assertEqual(self.tick(), {"status": "started", "commit": self.bad})
        (revert, base, failing), = self.gates
        self.assertEqual((base, failing), (self.tip, ["test_app"]))
        # The failure was confirmed first at the tip, scoped to the bad commit's parent.
        self.assertEqual(self.confirms, [(self.tip, self.good, ["test_app"])])
        self.assertEqual(self.origin_main(), revert)
        self.git("fetch", "--quiet", "origin")
        self.assertEqual(self.git("show", f"{revert}:app.py"), "good")
        self.assertEqual(self.git("show", f"{revert}:other.py"), "later")
        self.assertEqual(self.git("rev-parse", f"{revert}^"), self.tip)
        message = self.git("log", "-1", "--format=%B", revert)
        self.assertIn(f"{auto.TRAILER}: {self.bad}", message)
        self.assertIn("test_app", message)
        (event,) = self.events()
        self.assertEqual((event["kind"], event["status"], event["revert"]), (auto.EVENT_KIND, "reverted", revert))
        (page,) = self.pager.call_args_list
        self.assertEqual(page.args[1], f"{auto.CONDITION_PREFIX}.{self.bad[:12]}")
        self.assertNotIn("pending", self.state())
        self.assertIsNone(self.tick())
        self.assertFalse(self.request())

    def test_a_red_gate_pushes_nothing(self):
        self.request()
        self.tick(gate=self.gate(lambda revert: {"binding": {"head_commit": revert},
                                                  "result": {"passed": False, "failed_modules": ["test_x"]}}))
        self.assertEqual(self.origin_main(), self.tip)
        (event,) = self.events()
        self.assertEqual((event["status"], event["gate_failed_modules"]), ("gate_red", ["test_x"]))

    def test_main_moving_during_the_gate_refuses_the_push_and_retries_from_the_new_tip(self):
        self.request()

        def moved(revert):
            self.write("third.py", "x\n")
            self.commit("lands meanwhile")
            self.git("push", "--quiet", "origin", "main")
            return green(revert)
        self.tick(gate=self.gate(moved), now=1000.0)
        moved_tip = self.git("rev-parse", "main")
        self.assertEqual(self.origin_main(), moved_tip)
        # Ordinary traffic: deferred, not an error, and tried again from the new tip.
        self.assertEqual((self.events(), self.state()["pending"]["tries"]), ([], 1))
        self.assertIn("main moved", self.state()["pending"]["reason"])
        self.tick(now=1000.0 + auto.RETRY_SECONDS)
        (event,) = self.events()
        self.assertEqual(event["status"], "reverted")
        self.git("fetch", "--quiet", "origin")
        self.assertEqual(self.git("rev-parse", f"{self.origin_main()}^"), moved_tip)
        self.assertEqual(self.git("show", f"{self.origin_main()}:app.py"), "good")

    def test_refusals_push_nothing_and_never_run_the_gate(self):
        cases = {
            "automatic merging is off": dict(setup=lambda: setattr(self, "automerge", False)),
            "database schema": dict(paths=("agentos/storage/schema.py",)),
            "migration": dict(paths=("agentos/storage/migration_manifest.py",)),
        }
        for words, case in cases.items():
            with self.subTest(words):
                self.automerge = True
                self.service.graph.reset_mock()
                (case.get("setup") or (lambda: None))()
                commit = self.bad
                auto._save(auto.state_path(self.state_root), {})
                auto.request(self.state_root, commit, tip=self.tip, failing_modules=["test_app"],
                             changed_paths=list(case.get("paths", ("app.py",))), revert_applies=True)
                self.tick()
                (event,) = self.events()
                self.assertEqual(event["status"], "refused")
                self.assertIn(words, event["reason"])
        self.assertEqual(self.gates, [])
        self.assertEqual(self.origin_main(), self.tip)

    def test_an_automatic_revert_is_never_reverted_and_a_conflict_is_refused(self):
        self.request()
        self.tick()
        revert = self.origin_main()
        self.git("fetch", "--quiet", "origin")
        self.git("reset", "--quiet", "--hard", revert)
        self.assertTrue(self.request(revert))
        self.tick()
        self.assertIn("itself an automatic revert", self.events()[-1]["reason"])
        # A later edit of the same lines makes the revert conflict.
        self.write("app.py", "broken and edited\n")
        edited = self.commit("edits app")
        self.write("app.py", "edited again\n")
        self.commit("edits app again")
        self.git("push", "--quiet", "origin", "main")
        self.assertTrue(self.request(edited))
        self.tick()
        self.assertIn("does not apply cleanly", self.events()[-1]["reason"])
        self.assertEqual(len(self.gates), 1)

    def test_a_deferred_gate_is_tried_again_up_to_the_limit(self):
        self.request()
        busy = self.gate(FlyGateUnavailable("a core release is handing off"))
        self.tick(gate=busy, now=1000.0)
        self.assertEqual((self.state()["pending"]["tries"], self.events()), (1, []))
        self.assertIsNone(self.tick(gate=busy, now=1000.0 + auto.RETRY_SECONDS - 1))
        self.tick(gate=busy, now=1000.0 + auto.RETRY_SECONDS)
        self.tick(gate=busy, now=1000.0 + 2 * auto.RETRY_SECONDS)
        self.assertNotIn("pending", self.state())
        (event,) = self.events()
        self.assertEqual(event["status"], "deferred")
        self.assertEqual(self.origin_main(), self.tip)

    def test_a_short_fly_budget_defers_without_composing(self):
        self.request()
        self.used = self.ceiling
        self.tick(now=1000.0)
        self.assertEqual((self.gates, self.state()["pending"]["tries"]), ([], 1))

    def test_a_merge_commit_is_reverted_against_its_first_parent(self):
        self.git("checkout", "--quiet", "-b", "side", self.good)
        self.write("side.py", "side\n")
        self.commit("side work")
        self.git("checkout", "--quiet", "main")
        self.git("merge", "--quiet", "--no-ff", "-m", "merge side", "side")
        merge = self.git("rev-parse", "HEAD")
        self.git("push", "--quiet", "origin", "main")
        self.repeats = ["test_side"]
        auto.request(self.state_root, merge, tip=merge, failing_modules=["test_side"],
                     changed_paths=["side.py"], revert_applies=True)
        self.tick()
        revert = self.origin_main()
        self.git("fetch", "--quiet", "origin")
        self.assertEqual(self.git("ls-tree", "--name-only", revert).split(), ["app.py", "other.py"])

    def test_a_failure_that_does_not_repeat_withdraws_the_card_and_reverts_nothing(self):
        self.repeats = []
        self.request()
        self.tick()
        self.assertEqual((self.gates, self.origin_main()), ([], self.tip))
        (event,) = self.events()
        self.assertEqual(event["status"], "not_reproduced")
        self.assertIn("test_app passed when run again", event["reason"])
        (withdrawn,) = self.pager.call_args_list
        self.assertEqual(withdrawn, mock.call(self.service, f"{nightly_gate.FIRST_BAD_PREFIX}.{self.bad[:12]}",
                                              cleared=True))
        # Only some failing modules repeating is not enough either.
        self.service.graph.reset_mock()
        auto._save(auto.state_path(self.state_root), {})
        self.repeats = ["test_app"]
        auto.request(self.state_root, self.bad, tip=self.tip, failing_modules=["test_app", "test_flaky"],
                     changed_paths=["app.py"], revert_applies=True)
        self.tick()
        self.assertIn("test_flaky passed", self.events()[0]["reason"])
        self.assertEqual(self.gates, [])

    def test_a_confirming_gate_that_ran_nothing_defers(self):
        self.repeats = []
        self.request()
        attempt = lambda service, pending: auto.attempt_revert(
            service, pending, gate=lambda *args: {"result": {"passed": False, "failed_modules": [],
                                                             "infrastructure_blockers": ["fly"]}})
        auto.maybe_run(self.service, now=1000.0, attempt=attempt, start=lambda work: work())
        self.assertEqual((self.state()["pending"]["tries"], self.events()), (1, []))

    def test_the_disabled_nightly_hour_turns_it_off(self):
        self.request()
        with mock.patch.object(nightly_gate, "configured_hour", return_value=-1):
            self.assertIsNone(self.tick())
        self.assertEqual(self.gates, [])


if __name__ == "__main__":
    unittest.main()
