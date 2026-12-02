"""A planning job interrupted by the exact Fly transfer 412 is reconciled and queued again, bounded."""

import copy
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import planning_retry_transient as prt
from agentos.oracle.transport import OracleError
from agentos.runner.remote import RemoteError, TransportFailure
from agentos.storage.planning_worker import _failure_detail

CODE = prt.FLY_TRANSFER_412_CODE


class _FakeJobs:
    """The ServiceJobs surface the sweep uses, in memory; it never launches."""

    def __init__(self, rows, *, disposition="fenced_without_proposal"):
        self.rows = {row["job_id"]: row for row in rows}
        self.disposition = disposition
        self.reconciled, self.retried, self.reasons = [], [], []

    def snapshot(self):
        return [dict(row) for row in self.rows.values()]

    def get(self, job_id):
        return self.rows.get(job_id)

    def reconcile_job(self, job_id, *, expected_version):
        self.reconciled.append((job_id, expected_version))
        if isinstance(self.disposition, Exception):
            raise self.disposition
        self.rows[job_id] = {**self.rows[job_id], "version": expected_version + 1,
                             "reconciliation_required": False}
        return {"disposition": self.disposition}

    def retry(self, job_id, *, launch=True, expected_version=None, retry_kind=None, reason=None):
        assert launch is False, "the sweep queues; the resident job loop launches"
        assert retry_kind == "auto"
        self.retried.append((job_id, expected_version))
        self.reasons.append(reason)
        row = self.rows[job_id]
        self.rows[job_id] = {**row, "status": "queued", "attempt": row["attempt"] + 1, "version": row["version"] + 1}
        return self.rows[job_id]

    def launch(self, *args, **kwargs):
        raise AssertionError("the sweep must never launch an engine")


def _evidence(provider_started=True, **changes):
    """The Fly failure record fly_exec raises for the transfer 412, as remote_turn persists it."""
    failure = TransportFailure.refused(code=CODE, host="fly-codex", leg="transfer", detail=prt.FLY_TRANSFER_412)
    return {**failure.to_evidence(), "provider_started": provider_started, **changes}


def _remote_turn(evidence):
    """remote_turn's OracleError, as a planning error mapping."""
    error = OracleError("oracle.transport_unavailable", evidence)
    return {"code": error.code, "detail": error.detail}


def _planning_worker(exc):
    """What the planning worker stores for a handler failure that is not a refusal."""
    return {"code": "worker_outcome_unknown",
            "detail": {"code": str(exc.code), "detail": _failure_detail(exc)}}


def _wrapped(evidence):
    """The exact evidence through every planning wrapper that carries it."""
    return {"bare": evidence, "remote_turn": _remote_turn(evidence),
            "planning_worker": _planning_worker(OracleError("oracle.transport_unavailable", evidence))}


def _job(error, *, job_id="j", attempt=1, finished_at=1000.0, reconciliation_required=True, **extra):
    return {"job_id": job_id, "kind": "new_idea", "status": "error", "finished_at": finished_at,
            "attempt": attempt, "version": 7, "error": error,
            "reconciliation_required": reconciliation_required, **extra}


def _baseline(error):
    """The classification without the exact transfer 412 recognizer."""
    with mock.patch.object(prt, "_fly_transfer_412", return_value=False):
        return prt.transient_code(error), prt.will_retry(_job(error), 10_000.0)


class RecognitionTest(unittest.TestCase):
    def test_the_exact_transfer_412_is_recognized_through_planning_wrappers(self):
        for started in (True, False):
            for name, error in _wrapped(_evidence(started)).items():
                with self.subTest(provider_started=started, wrapper=name):
                    original = copy.deepcopy(error)
                    self.assertTrue(prt._fly_transfer_412(error))
                    self.assertEqual(prt.transient_code(error), CODE)
                    self.assertTrue(prt.will_retry(_job(error), 10_000.0))
                    self.assertEqual(error, original, "the original error evidence is preserved")
        stored = _planning_worker(OracleError("oracle.transport_unavailable", _evidence(True)))
        self.assertEqual(stored["detail"]["detail"]["detail"], prt.FLY_TRANSFER_412)
        self.assertIs(stored["detail"]["detail"]["provider_started"], True)

    def test_nearby_status_message_leg_and_wrapper_cases_gain_no_retry_eligibility(self):
        exact = prt.FLY_TRANSFER_412
        evidence = []
        for status in ("409", "404", "408", "500", "503"):
            evidence.append(_evidence(detail=exact.replace("412", status, 1)))
        for message in ('Machines API 412: {"error":"exec request failed: connection reset"}',
                        'Machines API 412: {"error":"machine not started"}',
                        'Machines API 412: {"error":"connection reset"}',
                        "Machines API 412: ", exact + " ", " " + exact, exact.upper(), exact[:-1], "", None):
            evidence.append(_evidence(detail=message))
        for leg in ("supervisor_boot", "engine_initialization", "artifact_handshake",
                    "containment_establishment", "Transfer", "", None):
            evidence.append(_evidence(leg=leg))
        for started in (None, 0, 1, "true", "false"):
            evidence.append(_evidence(provider_started=started))
        evidence.append({key: value for key, value in _evidence().items() if key != "provider_started"})
        for code in ("fly_exec.exec_rejected", "remote.command_failed", "fly_exec.exec_timeout",
                     "fly_exec.image_mismatch", "fly_exec.start_timeout"):
            evidence.append(_evidence(code=code))
        cases = [error for item in evidence for error in _wrapped(item).values()]
        # The exact evidence outside a planning wrapper, or below one too deep.
        for wrapper in ("oracle.turn_failed", "oracle.turn_timeout", "planning.preflight_rejected", "land.failed"):
            cases.append({"code": wrapper, "detail": _evidence()})
            cases.append({"code": "worker_outcome_unknown", "detail": {"code": wrapper, "detail": _evidence()}})
        deep = _evidence()
        for _ in range(4):
            deep = {"code": "oracle.transport_unavailable", "detail": deep}
        cases.append(deep)
        # A RemoteError straight from the transport records no provider_started.
        cases.append(_planning_worker(RemoteError(TransportFailure.refused(
            code=CODE, host="fly-codex", leg="transfer", detail=exact))))
        for error in cases:
            with self.subTest(error=error):
                self.assertFalse(prt._fly_transfer_412(error))
                self.assertEqual((prt.transient_code(error), prt.will_retry(_job(error), 10_000.0)),
                                 _baseline(error))

    def test_the_form_fly_sends_today_is_recognized(self):
        """Fly prefixes the gRPC status and ends the body with a newline (job
        c46dc3e7, 2026-11-25); both forms retry, with or without the newline."""
        live = 'Machines API 412: {"error":"failed_precondition: exec request failed: No child process (os error 10)"}'
        self.assertIn(live, prt.FLY_TRANSFER_412_FORMS)
        for text in (live, live + "\n", prt.FLY_TRANSFER_412 + "\n"):
            for started in (True, False):
                for name, error in _wrapped(_evidence(started, detail=text)).items():
                    with self.subTest(text=text, provider_started=started, wrapper=name):
                        self.assertTrue(prt._fly_transfer_412(error))
                        self.assertEqual(prt.transient_code(error), CODE)
        for text in (live + "\n\n", live + " ", " " + live, live.replace("failed_precondition", "unavailable"),
                     live.replace("412", "500", 1)):
            with self.subTest(text=text):
                self.assertFalse(prt._fly_transfer_412(_evidence(detail=text)))
        # Unknown provider start stays a person's call in the new form too.
        self.assertFalse(prt._fly_transfer_412(_evidence(None, detail=live + "\n")))

    def test_the_bare_412_status_alone_is_not_retried(self):
        for error in ({"code": "Machines API 412"}, {"code": "worker_outcome_unknown",
                      "detail": {"code": "RuntimeError", "detail": prt.FLY_TRANSFER_412}}):
            with self.subTest(error=error):
                self.assertIsNone(prt.transient_code(error))
                jobs = _FakeJobs([_job(error)])
                self.assertEqual(prt.retry_transient(jobs, now=10_000.0), [])
                self.assertEqual((jobs.reconciled, jobs.retried), ([], []))


class SweepTest(unittest.TestCase):
    def test_a_failed_job_is_reconciled_then_queued_once_when_due(self):
        for started in (True, False):
            with self.subTest(provider_started=started):
                error = _wrapped(_evidence(started))["planning_worker"]
                original = copy.deepcopy(error)
                jobs = _FakeJobs([_job(error)])
                due = 1000.0 + prt.BACKOFF_SECONDS[0]
                self.assertEqual(prt.retry_transient(jobs, now=due - 1), [
                    {"job_id": "j", "code": CODE, "action": "waiting", "reason": "backoff 1s"}])
                self.assertEqual((jobs.reconciled, jobs.retried), ([], []))
                self.assertEqual(prt.retry_transient(jobs, now=due), [
                    {"job_id": "j", "code": CODE, "action": "retried", "attempt": 2}])
                self.assertEqual(jobs.reconciled, [("j", 7)])
                self.assertEqual(jobs.retried, [("j", 8)], "the retry uses the reconciled version")
                self.assertEqual(jobs.reasons, [f"transient:{CODE}"])
                self.assertEqual(jobs.rows["j"]["status"], "queued")
                self.assertEqual(jobs.rows["j"]["error"], original)
                self.assertEqual(prt.retry_transient(jobs, now=due + 3600), [])
                self.assertEqual((len(jobs.reconciled), len(jobs.retried)), (1, 1))

    def test_the_worker_tick_retries_it_without_manual_action(self):
        jobs = _FakeJobs([_job(_wrapped(_evidence(True))["planning_worker"], finished_at=1.0)])
        supervisor = SimpleNamespace(jobs=jobs)
        with mock.patch("builtins.print"):
            report = prt.retry_transient_tick(supervisor, clock=lambda: 100.0)
            self.assertEqual(report, [{"job_id": "j", "code": CODE, "action": "retried", "attempt": 2}])
            self.assertIsNone(prt.retry_transient_tick(supervisor, clock=lambda: 101.0))
        self.assertEqual((jobs.reconciled, jobs.retried), ([("j", 7)], [("j", 8)]))

    def test_existing_backoff_and_attempt_limit_bound_the_retries(self):
        self.assertEqual(prt.MAX_AUTOMATIC_ATTEMPTS, 3)
        self.assertEqual(prt.BACKOFF_SECONDS, (300.0, 900.0))
        self.assertNotIn(CODE, prt.FLY_PRE_PROVIDER_CODES, "no fourth, final Fly attempt")
        self.assertNotIn(CODE, prt.ATTEMPT_LIMITS)
        jobs = _FakeJobs([_job(_wrapped(_evidence(True))["remote_turn"], reconciliation_required=False)])
        finished = 1000.0
        for attempt, wait in ((1, 300), (2, 900)):
            with self.subTest(attempt=attempt):
                self.assertEqual(prt.retry_transient(jobs, now=finished + wait - 1)[0]["action"], "waiting")
                self.assertEqual(prt.retry_transient(jobs, now=finished + wait), [
                    {"job_id": "j", "code": CODE, "action": "retried", "attempt": attempt + 1}])
                finished += wait + 1
                jobs.rows["j"].update(status="error", finished_at=finished)
        self.assertFalse(prt.will_retry(jobs.rows["j"], finished + 10_000))
        for _ in range(2):
            self.assertEqual(prt.retry_transient(jobs, now=finished + 10_000), [
                {"job_id": "j", "code": CODE, "action": "left", "reason": "attempts_exhausted"}])
        self.assertEqual(len(jobs.retried), 2)
        self.assertEqual(jobs.rows["j"]["attempt"], 3)
        jobs = _FakeJobs([_job(_wrapped(_evidence(False))["bare"], attempt=2)])
        self.assertEqual(prt.retry_transient(jobs, now=10_000.0, limit=2)[0]["reason"], "attempts_exhausted")
        self.assertEqual((jobs.reconciled, jobs.retried), ([], []))

    def test_recovered_rolled_back_and_failed_reconciliation_queue_no_retry(self):
        outcomes = [("publication_recovered", "reconciled", "published")]
        outcomes += [(disposition, "reconciled", "rolled_back") for disposition in sorted(prt.ROLLED_BACK_DISPOSITIONS)]
        outcomes += [(RuntimeError("storage.planning_reconciliation_ineligible"), "left",
                      "RuntimeError: storage.planning_reconciliation_ineligible")]
        for disposition, action, reason in outcomes:
            with self.subTest(disposition=disposition):
                jobs = _FakeJobs([_job(_wrapped(_evidence(True))["planning_worker"])], disposition=disposition)
                self.assertEqual(prt.retry_transient(jobs, now=10_000.0), [
                    {"job_id": "j", "code": CODE, "action": action, "reason": reason}])
                self.assertEqual(jobs.reconciled, [("j", 7)])
                self.assertEqual(jobs.retried, [])
        # A reconciliation that did not settle this exact version is a conflict.
        jobs = _FakeJobs([_job(_wrapped(_evidence(True))["planning_worker"])])
        jobs.reconcile_job = lambda job_id, *, expected_version: {"disposition": "fenced_without_proposal"}
        self.assertEqual(prt.retry_transient(jobs, now=10_000.0)[0]["reason"],
                         "RuntimeError: storage.job_retry_version_conflict")
        self.assertEqual(jobs.retried, [])


if __name__ == "__main__":
    unittest.main()
