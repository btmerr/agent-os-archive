"""Disposable bare Git repositories prove operator continuation and refusal paths."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

from test_operator_tool import OperatorTestCase, git, git_out
from tools import landing_candidate, landing_queue


class OperatorContinuationTest(OperatorTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.base / "state" / "landing-queue"
        self.clone = self.make_clone({})

    def submit(self, **limits):
        return landing_queue.submit(self.root, worktree=self.clone,
            head=git_out(self.clone, "rev-parse", "HEAD"),
            shas=[git_out(self.clone, "rev-parse", "HEAD")], expect=1, **limits)

    def result(self):
        return json.loads((self.root / "results" / "000001.json").read_text())

    def proof(self, request):
        from agentos.release_checks import record_landing_receipt, record_landing_push
        record = record_landing_receipt(self.root.parent, candidate=request["head"],
            tree=request["tree"], base_commit=request["base"], exit_code=0, python=sys.executable,
            contract_root=Path(request["candidate"]), verdict={"passed": True, "complete": True,
                "checks": [{"checks": ["fixture-proof"], "exit_code": 0}],
                "executed_checks": ["fixture-proof"], "required_checks": ["fixture-proof"]})
        record_landing_push(self.root.parent, candidate=request["head"], tree=request["tree"],
                            record_id=record["record_id"], exit_code=0)

    def test_a_candidate_keeps_its_base_after_main_moves_past_the_commit(self):
        """2026-11-01: landings 000004/000005 refused when main moved past the commit's parent."""
        other = self.base / "other"
        git(self.base, "clone", "-q", str(self.base / "origin.git"), "other")
        (other / "other.txt").write_text("other\n")
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "other")
        git(other, "push", "-q", "origin", "main")
        git(self.clone, "fetch", "-q", "origin")
        base = git_out(self.clone, "rev-parse", "origin/main")
        head = git_out(self.clone, "rev-parse", "HEAD")
        self.assertNotEqual(git_out(self.clone, "rev-parse", "HEAD^"), base)
        target = self.base / "candidate"
        retained = landing_candidate.retain(self.clone, target, head, [head])
        self.assertEqual(retained["base"], base)
        self.assertEqual(git_out(target, "rev-parse", "refs/remotes/origin/main"), base)
        self.assertEqual(git_out(target, "rev-parse", "HEAD"), head)
        self.assertEqual(git_out(target, "for-each-ref", "refs/agentos/"), "")

    def test_submit_session_ends_and_a_new_worker_resumes_the_retained_candidate(self):
        # Admission is a separate process, so no in-memory callback survives.
        code = """from pathlib import Path
from tools.landing_queue import submit
import sys
submit(Path(sys.argv[1]), worktree=Path(sys.argv[2]), head=sys.argv[3], shas=[sys.argv[3]], expect=1)
"""
        head = git_out(self.clone, "rev-parse", "HEAD")
        subprocess.run([sys.executable, "-c", code, str(self.root), str(self.clone), head],
                       cwd=Path(__file__).resolve().parents[1], check=True)
        [request] = landing_queue.pending(self.root)
        shutil.rmtree(self.clone)
        calls = []

        def busy(body):
            calls.append(body["shas"])
            return subprocess.CompletedProcess([], 2, "LANDING-LOCK BUSY\n")

        with mock.patch.object(landing_queue, "run_land", busy):
            self.assertEqual(landing_queue.drain(self.root, once=True), 0)
        [waiting] = landing_queue.pending(self.root)
        self.assertEqual(calls, [[head]])
        self.assertEqual(self.result()["status"], "waiting")
        waiting["due_at"] = 0
        landing_queue._write_json(self.root / "requests" / "000001.json", waiting)
        # A fresh interpreter represents the restarted worker. Only its gate
        # adapter is fake; it pushes exclusively to our disposable bare origin.
        self.proof(request)
        worker = """from pathlib import Path
from tools import landing_queue
import subprocess, sys
def fake_gate(request):
 subprocess.run(['git', '-C', request['candidate'], 'push', '-q', 'origin', request['head'] + ':main'], check=True)
 return subprocess.CompletedProcess([], 0, 'PUSHED ' + request['head'] + '\\n')
landing_queue.run_land = fake_gate
raise SystemExit(landing_queue.drain(Path(sys.argv[1]), once=True))
"""
        subprocess.run([sys.executable, "-c", worker, str(self.root)],
                       cwd=Path(__file__).resolve().parents[1], check=True)
        self.assertEqual(self.result()["status"], "pushed")
        self.assertEqual(git_out(self.base, "--git-dir", str(self.base / "origin.git"), "rev-parse", "main"), head)

    def test_recovered_active_push_requires_remote_and_immutable_gate_record(self):
        request = self.submit()
        landing_queue.take(self.root)
        git(Path(request["candidate"]), "push", "-q", "origin", "HEAD:main")
        self.proof(request)
        with mock.patch.object(landing_queue, "run_land", side_effect=AssertionError("no replay")):
            landing_queue.drain(self.root, once=True)
        self.assertEqual(self.result()["status"], "pushed")

    def test_interrupted_attempt_without_proof_is_blocked_without_replay(self):
        request = self.submit()
        landing_queue.take(self.root)
        git(Path(request["candidate"]), "push", "-q", "origin", "HEAD:main")
        with mock.patch.object(landing_queue, "run_land", side_effect=AssertionError("unknown effect")):
            landing_queue.drain(self.root, once=True)
        self.assertEqual(self.result()["reason"], "worker_outcome_unknown")
        # Reconciliation reads the candidate later, so it stays.
        self.assertTrue(Path(request["candidate"]).is_dir())

    def test_push_with_failed_post_push_handoff_retains_verified_push_outcome(self):
        request = self.submit()
        self.proof(request)
        git(Path(request["candidate"]), "push", "-q", "origin", "HEAD:main")
        failed_handoff = subprocess.CompletedProcess([], 2,
            "PUSHED " + request["head"] + "\ncanonical handoff unavailable\n")
        with mock.patch.object(landing_queue, "run_land", return_value=failed_handoff):
            self.assertEqual(landing_queue.drain(self.root, once=True), 0)
        self.assertEqual((self.result()["status"], self.result()["pushed"], self.result()["reason"]),
                         ("pushed", request["head"], "post_push_handoff_failed"))
        self.assertFalse(Path(request["candidate"]).exists())

    def test_cancelled_pending_request_never_invokes_landing(self):
        self.submit()
        self.assertTrue(landing_queue.cancel(self.root, "000001"))
        [pending] = landing_queue.status(self.root)
        self.assertEqual(pending["state"], "cancelled")
        self.assertTrue(pending["execution_pending"])
        with mock.patch.object(landing_queue, "run_land", side_effect=AssertionError("cancelled")):
            landing_queue.drain(self.root, once=True)
        self.assertEqual(self.result()["reason"], "cancelled")
        self.assertFalse(landing_queue.status(self.root)[0]["execution_pending"])

    def test_deadline_and_attempt_budget_prevent_effect(self):
        request = self.submit(max_attempts=1)
        request["attempts"] = 1
        landing_queue._write_json(self.root / "requests" / "000001.json", request)
        with mock.patch.object(landing_queue, "run_land", side_effect=AssertionError("exhausted")):
            landing_queue.drain(self.root, once=True)
        self.assertEqual(self.result()["reason"], "attempt_budget_exhausted")

    def test_expired_deadline_prevents_effect(self):
        request = self.submit()
        request["deadline"] = 1
        landing_queue._write_json(self.root / "requests" / "000001.json", request)
        with mock.patch.object(landing_queue, "run_land", side_effect=AssertionError("expired")):
            landing_queue.drain(self.root, once=True)
        self.assertEqual(self.result()["reason"], "deadline_exhausted")

    def test_changed_push_destination_prevents_effect(self):
        request = self.submit()
        git(Path(request["candidate"]), "remote", "set-url", "--push", "origin", "wrong-destination")
        with mock.patch.object(landing_queue, "run_land", side_effect=AssertionError("redirected")):
            landing_queue.drain(self.root, once=True)
        self.assertEqual(self.result()["reason"], "landing_push_destination_changed")

    def test_changed_fetch_destination_with_original_push_url_prevents_effect(self):
        request = self.submit()
        other = self.base / "other-origin.git"
        git(self.base, "init", "-q", "-b", "main", "--bare", str(other))
        retained = Path(request["candidate"])
        git(retained, "remote", "set-url", "origin", str(other))
        git(retained, "remote", "set-url", "--push", "origin", request["origin"])
        self.assertEqual(git_out(retained, "remote", "get-url", "--push", "origin"), request["origin"])
        with mock.patch.object(landing_queue, "run_land", side_effect=AssertionError("redirected fetch")):
            landing_queue.drain(self.root, once=True)
        self.assertEqual(self.result()["reason"], "landing_fetch_destination_changed")

    def test_custom_state_root_propagates_in_a_fresh_process_without_hiding_host_toolchain(self):
        home = self.base / "disposable-home"
        interpreter = home / ".local/state/agent-os-v1/postgres-python/bin/python"
        interpreter.parent.mkdir(parents=True)
        interpreter.write_text("disposable toolchain lookup fixture\n")
        custom = self.base / "custom-state"
        script = """import json, sys
from pathlib import Path
from tools import operator, fastlane, landing_queue
from agentos.release_checks import record_landing_receipt, landing_receipt_path
record_landing_receipt(fastlane.STATE, candidate='a'*40, tree='fixture-tree', base_commit='b'*40,
 verdict={}, exit_code=2, python=sys.executable)
print(json.dumps({'operator': str(operator.STATE_DIR), 'fastlane': str(fastlane.STATE),
 'queue': str(landing_queue.default_root()), 'prove_python': operator.PROVE_PYTHON,
 'gate_python': str(fastlane.GATE_PYTHON), 'receipt': str(landing_receipt_path(fastlane.STATE, 'a'*40))}))
"""
        done = subprocess.run([sys.executable, "-c", script], check=True, capture_output=True, text=True,
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "HOME": str(home), "AGENTOS_STATE_ROOT": str(custom)})
        result = json.loads(done.stdout)
        self.assertEqual((result["operator"], result["fastlane"]), (str(custom), str(custom)))
        self.assertEqual(result["queue"], str(custom / "landing-queue"))
        self.assertEqual((result["prove_python"], result["gate_python"]), (str(interpreter), str(interpreter)))
        self.assertTrue(Path(result["receipt"]).is_file())
        self.assertTrue(Path(result["receipt"]).is_relative_to(custom))

    def test_red_gate_is_terminal_and_is_not_retried_on_next_tick(self):
        request = self.submit()
        red = subprocess.CompletedProcess([], 2, "RED: focused lane failed\n")
        with mock.patch.object(landing_queue, "run_land", return_value=red) as runner:
            self.assertEqual(landing_queue.drain(self.root, once=True), 1)
            landing_queue.drain(self.root, once=True)
        runner.assert_called_once()
        self.assertEqual(self.result()["status"], "refused")
        # A settled request's full-clone candidate is removed (2026-11-14: 129 GiB).
        self.assertFalse(Path(request["candidate"]).exists())

    def test_recorded_busy_result_recovers_without_repeating_the_attempt(self):
        request = self.submit()
        active = landing_queue.take(self.root)
        previous = {"id": active["id"], "shas": active["shas"], "attempt": active["attempts"],
                    "status": "waiting", "reason": "landing_lock_busy", "due_at": 99999999999}
        landing_queue._write_json(self.root / "results" / "000001.json", previous)
        with mock.patch.object(landing_queue, "run_land", side_effect=AssertionError("not due")):
            landing_queue.drain(self.root, once=True)
        self.assertEqual(landing_queue.pending(self.root)[0]["shas"], request["shas"])

    def test_native_gate_record_tampering_does_not_reconcile_a_remote_push(self):
        request = self.submit()
        landing_queue.take(self.root)
        git(Path(request["candidate"]), "push", "-q", "origin", "HEAD:main")
        self.proof(request)
        path = self.root.parent / "verification-evidence" / "landing" / request["head"] / "release-record.json"
        body = json.loads(path.read_text())
        body["result"]["covered_checks"] = ["unexecuted-check"]
        path.write_text(json.dumps(body))
        with mock.patch.object(landing_queue, "run_land", side_effect=AssertionError("no replay")):
            landing_queue.drain(self.root, once=True)
        self.assertEqual(self.result()["reason"], "worker_outcome_unknown")
        # Reconciliation reads the candidate later, so it stays.
        self.assertTrue(Path(request["candidate"]).is_dir())

    def test_other_host_and_competing_drainer_do_not_claim_request(self):
        self.submit()
        with mock.patch.object(landing_candidate, "host", return_value="other-host"):
            self.assertIsNone(landing_queue.take(self.root))
        with landing_queue.locked(self.root, "drainer"):
            self.assertEqual(landing_queue.drain(self.root, once=True), 0)
        self.assertEqual(len(landing_queue.pending(self.root)), 1)

    def test_exact_sha_mismatch_refuses_before_existing_gate(self):
        with mock.patch.object(self.tool, "run_prelanding", side_effect=AssertionError("changed")):
            code, _ = self.run_capture(self.tool.land, str(self.clone), commits=["a" * 40])
        self.assertEqual(code, 2)

    def test_default_cli_admission_preserves_serial_and_delivers(self):
        with mock.patch.object(landing_queue, "default_root", return_value=self.root):
            code, _ = self.run_capture(self.tool.main,
                ["land", str(self.clone), "--expect", "1", "--serial", "--delivers", "idea-fixture"])
        self.assertEqual(code, 0)
        [request] = landing_queue.pending(self.root)
        self.assertTrue(request["serial"])
        self.assertEqual(request["delivers"], "idea-fixture")

    def test_status_reads_wait_active_and_blocked_without_changing_queue(self):
        self.submit()
        landing_queue._write_json(self.root / "supervisor.json",
            {"host": landing_candidate.host(), "observed_at": landing_queue.time.time(), "pid": 123})
        [waiting] = landing_queue.status(self.root, "000001")
        self.assertEqual((waiting["state"], waiting["next_action"]), ("waiting", "land"))
        landing_queue.take(self.root)
        self.assertEqual(landing_queue.status(self.root, "000001")[0]["state"], "running")
        with mock.patch.object(landing_queue, "run_land", side_effect=AssertionError("unknown")):
            landing_queue.drain(self.root, once=True)
        [blocked] = landing_queue.status(self.root, "000001")
        self.assertEqual((blocked["state"], blocked["next_action"], blocked["reason"]),
                         ("blocked", "reconcile", "worker_outcome_unknown"))
        self.assertFalse(blocked["outcome"]["satisfied"])
        self.assertNotIn("goal", json.dumps(blocked).lower())

    def test_status_cli_returns_json_and_absent_lookup_is_read_only(self):
        self.submit()
        with mock.patch.object(landing_queue, "default_root", return_value=self.root):
            code, output = self.run_capture(self.tool.main, ["landing-status", "000001"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["id"], "000001")
        absent = self.base / "absent-queue"
        self.assertEqual(landing_queue.status(absent), [])
        self.assertFalse(absent.exists())

    def test_status_excludes_another_host_without_reading_its_candidate(self):
        self.submit()
        with mock.patch.object(landing_candidate, "host", return_value="different-host"):
            self.assertEqual(landing_queue.status(self.root), [])

    def test_legacy_queued_and_active_requests_remain_visible_without_replay_or_migration(self):
        original = {"worktree": str(self.clone), "head": git_out(self.clone, "rev-parse", "HEAD"),
                    "shas": [git_out(self.clone, "rev-parse", "HEAD")], "expect": 1, "submitted_at": 1}
        snapshots = {}
        for number, location in ((1, "requests"), (2, "active")):
            identity = f"{number:06d}"
            path = self.root / location / f"{identity}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"id": identity, **original}))
            snapshots[path] = path.read_bytes()
        with mock.patch.object(landing_queue, "run_land", side_effect=AssertionError("legacy authority")):
            self.assertEqual(landing_queue.drain(self.root, once=True), 0)
        with mock.patch.object(landing_queue, "default_root", return_value=self.root):
            code, output = self.run_capture(self.tool.main, ["landing-status"])
        self.assertEqual(code, 0)
        rows = json.loads(output)
        self.assertEqual({row["id"] for row in rows}, {"000001", "000002"})
        for row in rows:
            self.assertEqual((row["state"], row["reason"], row["next_action"]),
                ("blocked", "legacy_request_requires_readmission", "readmit_exact_candidate"))
            self.assertFalse(row["outcome"]["satisfied"])
        for path, before in snapshots.items():
            self.assertEqual(path.read_bytes(), before)

    def test_pending_status_and_admission_output_expose_missing_host_worker(self):
        with mock.patch.object(landing_queue, "default_root", return_value=self.root):
            code, output = self.run_capture(self.tool.main, ["land", str(self.clone)])
        self.assertEqual(code, 0)
        self.assertIn("waiting_for_worker", output)
        self.assertEqual(landing_queue.status(self.root)[0]["state"], "waiting_for_worker")

    def test_active_request_with_stale_supervisor_exposes_recovery_wait(self):
        self.submit()
        landing_queue.take(self.root)
        landing_queue._write_json(self.root / "supervisor.json",
            {"host": landing_candidate.host(), "observed_at": landing_queue.time.time() - 61, "pid": 123})
        [active] = landing_queue.status(self.root)
        self.assertEqual((active["state"], active["next_action"]),
                         ("waiting_for_worker", "start_submission_host_worker"))
        self.assertFalse(active["worker_available"])
        self.assertTrue(active["recovery_required"])
        landing_queue._write_json(self.root / "supervisor.json",
            {"host": landing_candidate.host(), "observed_at": landing_queue.time.time() - 61, "pid": 123})
        self.assertEqual(landing_queue.status(self.root)[0]["state"], "waiting_for_worker")

    def test_deadline_is_forwarded_to_existing_landclean_driver(self):
        future = self.tool.time.time() + 100
        completed = subprocess.CompletedProcess([], 0)
        with mock.patch.object(self.tool.subprocess, "run", return_value=completed) as runner:
            self.tool.run_landclean(self.clone, ["a" * 40], deadline=future)
        self.assertEqual(runner.call_args.kwargs["env"]["AGENTOS_LANDING_DEADLINE"], str(future))
        self.assertEqual(runner.call_args.args[0][-1], f"--deadline={future}")

    def test_invalid_deadline_is_refused_before_admission_or_gate(self):
        for value in (float("nan"), float("inf"), 1):
            with self.subTest(value=value), mock.patch.object(self.tool, "run_landclean") as gate:
                code, _ = self.run_capture(self.tool.land, str(self.clone), deadline=value)
                self.assertEqual(code, 2)
                gate.assert_not_called()
