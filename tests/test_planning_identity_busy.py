"""Planning capacity deferrals, using disposable files and in-memory storage seams."""

import copy
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos.oracle.remote_turn import FlyOracleTransport, worker_turn
from agentos.oracle.transport import OracleError
from agentos.runner.linux_sandbox import LinuxSandboxError
from agentos.storage.database import StorageError
from agentos.storage.planning_worker import CAPACITY_CODE, PlanningWorker


BUSY = "egress.linux_identity_busy"
WRAPPED = "containment or worker unavailable: LinuxSandboxError: " + BUSY + ": 1001"


class MemoryJobs:
    """Deterministic claim/version and finish seams; no SQL or database driver."""

    def __init__(self):
        self.row = {"id": "job", "kind": "reply", "version": 0, "attempt": 1,
                    "status": "queued", "reconciliation_required": False}
        self.token = None
        self.history = []

    def get(self, scope, project, job_id, **options):
        assert job_id == self.row["id"]
        return copy.deepcopy(self.row)

    def claim(self, scope, project, job_id, *, expected_version, lease_seconds):
        assert self.row["status"] == "queued"
        assert expected_version == self.row["version"]
        self.token = "claim-" + str(self.row["attempt"])
        self.row.update(status="running", version=expected_version + 1)
        return {"token": self.token, "attempt": self.row["attempt"], "request": {"conversation_id": "c"}}

    def finish(self, scope, project, job_id, token, **outcome):
        if token != self.token or self.row["status"] != "running":
            raise StorageError("storage.job_claim_refused")
        self.history.append(copy.deepcopy(outcome))
        self.row.update(status="error" if "error_code" in outcome else "done",
                        version=self.row["version"] + 1,
                        reconciliation_required=outcome.get("error_code") == "worker_outcome_unknown")

    def retry(self, conn, scope, project, job_id, *, expected_version, **attribution):
        assert self.row["status"] == "error"
        assert expected_version == self.row["version"]
        self.token = None
        self.row.update(status="queued", version=expected_version + 1,
                        attempt=self.row["attempt"] + 1, **attribution)


class IdentityBusyTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.jobs = MemoryJobs()
        self.scope = SimpleNamespace(principal="acting-principal", workspace="workspace")
        self.handler = mock.Mock(side_effect=OracleError("oracle.transport_unavailable", WRAPPED))
        self.graph = mock.Mock()
        self.graph.planning_job_nodes.return_value = []
        self.attempt = mock.Mock()
        self.attempt.graph.return_value = self.graph
        self.enterContext(mock.patch("agentos.storage.planning_worker.JobStore", return_value=self.jobs))
        self.enterContext(mock.patch("agentos.storage.planning_worker.PlanningAttempt", return_value=self.attempt))
        self.lease = self.enterContext(mock.patch("agentos.storage.planning_worker._WorkerLease"))
        self.select = self.enterContext(mock.patch("agentos.storage.node_reads.select", return_value=[]))
        self.allowed = self.enterContext(mock.patch("agentos.storage.job_service.retry_allowed"))
        self.retry = self.enterContext(mock.patch("agentos.storage.service_jobs.retry_attempt",
                                                  side_effect=self.jobs.retry))
        self.fence = self.enterContext(mock.patch("agentos.storage.database.FencedDatabase",
                                                  side_effect=self.fenced_database))
        self.hook = mock.Mock()
        self.worker = PlanningWorker(object(), object(), self.scope, "project",
            handlers={"reply": self.handler}, stream_root=self.root / "streams", on_failure=self.hook)

    def fenced_database(self, database, scope, project, *, identity, validate, scope_error):
        self.assertIs(database, self.worker.database)
        self.assertIs(scope, self.scope)
        self.assertEqual((project, identity, scope_error),
                         ("project", ("planning-retry", "job"), "storage.planning_retry_scope_mismatch"))

        @contextmanager
        def transaction(actual_scope):
            self.assertIs(actual_scope, scope)
            conn = object()
            validate(conn)
            yield conn
            validate(conn)
        return SimpleNamespace(transaction=transaction)

    def run_attempt(self):
        return self.worker.run("job", expected_version=self.jobs.row["version"])

    def assert_no_retry(self):
        with self.assertRaises(OracleError):
            self.run_attempt()
        self.assertEqual(self.jobs.row["status"], "error")
        self.assertTrue(self.jobs.row["reconciliation_required"])
        self.assertEqual(self.jobs.history[-1]["error_code"], "worker_outcome_unknown")
        self.fence.assert_not_called()
        self.retry.assert_not_called()

    def test_repeated_contention_queues_same_job_until_later_claim_completes(self):
        # More deferrals than the bounded transient retry budget; no sweep or
        # reconciliation and no recursive handler invocation is needed.
        for number in range(1, 5):
            with self.assertRaises(OracleError):
                self.run_attempt()
            row = self.jobs.row
            self.assertEqual((row["id"], row["status"], row["attempt"]), ("job", "queued", number + 1))
            self.assertFalse(row["reconciliation_required"])
            self.assertEqual((row["retry_kind"], row["reason"], row["retry_actor"]),
                             ("auto", "capacity: " + BUSY, "acting-principal"))
            self.assertEqual(self.jobs.history[-1]["error_code"], BUSY)
            self.assertEqual(self.jobs.history[-1]["error_detail"],
                             {"code": "oracle.transport_unavailable",
                              "detail": str(self.handler.side_effect)})
            self.assertEqual(self.handler.call_count, number, "one handler call per worker claim")
            self.assertEqual(self.allowed.call_count, 2 * number, "admission checked at both fence boundaries")
            self.assertEqual(self.retry.call_args.kwargs["expected_version"], row["version"] - 1)
            self.assertEqual(self.hook.call_count, number)
        result = {"conversation_id": "c", "state": "PLANNING"}
        self.handler.side_effect = None
        self.handler.return_value = result
        self.assertEqual(self.run_attempt(), result)
        self.assertEqual((self.jobs.row["status"], self.jobs.row["attempt"]), ("done", 5))
        self.assertEqual(self.retry.call_count, 4)
        self.assertEqual(self.handler.call_count, 5)
        self.attempt.renew.assert_called_once_with(lease_seconds=300)

    def test_direct_identity_busy_uses_same_deferral(self):
        self.handler.side_effect = LinuxSandboxError(BUSY, "1001")
        with self.assertRaises(LinuxSandboxError):
            self.run_attempt()
        self.assertEqual(self.jobs.row["status"], "queued")
        self.assertEqual(self.jobs.history[-1]["error_code"], BUSY)

    def test_unrelated_transport_errors_and_code_mentions_do_not_retry(self):
        cases = [
            OracleError("oracle.transport_unavailable", "connection reset"),
            OracleError("oracle.transport_unavailable", "containment or worker unavailable"),
            OracleError("oracle.transport_unavailable", WRAPPED.replace(BUSY, "egress.linux_unavailable")),
            OracleError("oracle.transport_unavailable", WRAPPED.replace(BUSY, BUSY + "_other")),
            OracleError("oracle.transport_unavailable", WRAPPED.replace("LinuxSandboxError", "RuntimeError")),
            OracleError("oracle.transport_unavailable", "reported earlier: " + WRAPPED),
            OracleError("oracle.transport_unavailable", {"detail": WRAPPED, "code": BUSY}),
            OracleError("oracle.turn_failed", WRAPPED),
        ]
        for error in cases:
            with self.subTest(error=str(error)):
                self.jobs.row.update(status="queued")
                self.handler.side_effect = error
                self.assert_no_retry()

    def test_conversation_mission_and_unreadable_publications_prevent_retry(self):
        for publication in ("Conversation", "Mission", "unreadable"):
            with self.subTest(publication=publication):
                self.jobs.row.update(status="queued")
                self.graph.planning_job_nodes.return_value = [object()] if publication == "Conversation" else []
                self.graph.planning_job_nodes.side_effect = OSError("unreadable") if publication == "unreadable" else None
                self.select.return_value = [object()] if publication == "Mission" else []
                self.assert_no_retry()
                self.assertEqual(self.jobs.history[-1]["error_detail"]["cause"], BUSY)

    def test_stale_claim_cannot_finish_or_requeue(self):
        def lost_claim(*unused):
            self.jobs.token = "replacement-claim"
            raise OracleError("oracle.transport_unavailable", WRAPPED)
        self.handler.side_effect = lost_claim
        with self.assertRaises(OracleError):
            self.run_attempt()
        self.assertEqual(self.jobs.row["status"], "running")
        self.assertEqual(self.jobs.token, "replacement-claim")
        self.assertEqual(self.jobs.history, [])
        self.fence.assert_not_called()
        self.retry.assert_not_called()

    def test_retry_admission_refusal_leaves_deferral_for_owner(self):
        self.allowed.side_effect = StorageError("planning.retry.idea_retired")
        with self.assertLogs("agentos.storage.planning_worker", level="ERROR"), self.assertRaises(OracleError):
            self.run_attempt()
        self.assertEqual(self.jobs.row["status"], "error")
        self.assertEqual(self.jobs.history[-1]["error_code"], BUSY)
        self.retry.assert_not_called()

    def test_other_job_kinds_do_not_gain_automatic_retry(self):
        self.jobs.row["kind"] = "other"
        self.worker.handlers["other"] = self.handler
        self.assert_no_retry()

    def test_remote_capacity_still_queues_through_fenced_retry_admission(self):
        self.handler.side_effect = OracleError(CAPACITY_CODE, "all eligible hosts busy")
        with self.assertRaises(OracleError):
            self.run_attempt()
        self.assertEqual(self.jobs.row["status"], "queued")
        self.assertEqual(self.jobs.history[-1]["error_code"], CAPACITY_CODE)
        self.assertEqual(self.jobs.row["reason"], "capacity: " + CAPACITY_CODE)
        self.assertEqual(self.allowed.call_count, 2)
        self.retry.assert_called_once()

    def test_actual_oracle_worker_status_wrapping_is_retryable(self):
        # Run the real status producer and consumer with only containment and
        # transport seams stubbed. No sandbox, process, socket or service runs.
        root = self.root / "turn"
        root.mkdir()
        (root / "request.json").write_text(json.dumps({"files": {}}))
        with tarfile.open(root / "snapshot.tar.gz", "w:gz"):
            pass
        with mock.patch("signal.signal"), mock.patch("agentos.runner.linux_sandbox.run_oracle_readonly",
                side_effect=LinuxSandboxError(BUSY, "1001")):
            worker_turn(root)
        status = json.loads((root / "status.json").read_text())
        transport = object.__new__(FlyOracleTransport)
        transport._turn = SimpleNamespace(host=SimpleNamespace(repository_path="/repository"))
        transport.fly = mock.Mock()
        transport.fly.remaining.return_value = 60
        transport._adopt = mock.Mock(return_value="/turn")
        transport._call = mock.Mock(return_value={"stdout": json.dumps(
            {"stdout": "", "transcript": "", "status": status})})

        def handler(*unused):
            return transport._run_leased({}, b"", "key", stream_path=None)
        self.handler.side_effect = handler
        with self.assertRaises(OracleError) as caught:
            self.run_attempt()
        self.assertEqual(caught.exception.detail, WRAPPED)
        self.assertEqual(self.jobs.row["status"], "queued")
        self.assertEqual(self.jobs.history[-1]["error_code"], BUSY)


if __name__ == "__main__":
    unittest.main()
