"""Transient planning failures are retried automatically, bounded and never for planner refusals."""

import time
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from agentos import planning_retry_transient as prt


class _Jobs:
    def __init__(self, rows):
        self.rows = {row["job_id"]: row for row in rows}
        self.retried, self.reconciled = [], []
        self.reasons = []

    def snapshot(self):
        return list(self.rows.values())

    def get(self, job_id):
        return self.rows.get(job_id)

    def reconcile_job(self, job_id, *, expected_version):
        self.reconciled.append((job_id, expected_version))
        self.rows[job_id] = {**self.rows[job_id], "version": expected_version + 1, "reconciliation_required": False}
        return {"disposition": "fenced_without_proposal"}

    def retry(self, job_id, *, launch=True, expected_version=None, retry_kind=None, reason=None):
        assert launch is False, "housekeeping queues; the resident loop launches"
        assert retry_kind == 'auto'
        assert reason.startswith('transient:')
        self.retried.append((job_id, expected_version))
        self.reasons.append(reason)
        self.rows[job_id] = {**self.rows[job_id], "status": "queued", "attempt": self.rows[job_id]["attempt"] + 1}
        return self.rows[job_id]


def _job(job_id, code, *, attempt=1, kind="new_idea", status="error", nested=False, **extra):
    error = {"code": "worker_outcome_unknown", "detail": {"code": code, "detail": code}} if nested else {"code": code}
    # The keys of storage.job_views.JobViews.read(), which the core serves.
    return {"job_id": job_id, "kind": kind, "status": status, "finished_at": 1.0, "attempt": attempt,
            "version": 7, "error": error, "reconciliation_required": False, **extra}


def _fly_failure(code, **extra):
    return {"code": code, "host": "fly-codex", "leg": "transfer", "provider_started": False,
            "detail": "Machine runs ''; hosts.json pins 'registry.fly.io/worker@sha256:pin'", **extra}


class FlyPreProviderRetryTest(unittest.TestCase):
    def test_remote_turn_preserves_evidence_and_fences_started_or_uncertain_providers(self):
        from agentos.oracle import remote_turn
        from agentos.oracle.transport import OracleError
        from agentos.runner import fly_exec
        from agentos.runner.remote import RemoteHost
        from tests.test_fly_exec import TurnMachines, carried, fly_entry

        cases = (("empty", False, "fly_exec.image_mismatch"),
                 ("push", False, "fly_exec.exec_timeout"),
                 ("launch", None, None), ("poll", True, None), ("existing", None, None))
        for phase, started, expected in cases:
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                host = RemoteHost.from_dict(fly_entry(root, machine="m1machine"))
                worker = TurnMachines()
                fly = worker.transport(root)
                delegate = SimpleNamespace(engine_id="claude", model="test")
                delegate.run_turn = lambda **kwargs: delegate._runner(
                    ["claude"], workdir=root, prompt="inspect", timeout_seconds=900, stream_path=None)
                transport = remote_turn.FlyOracleTransport(delegate, host, state_root=root, fly=fly)
                original = worker.http

                def http(method, url, body, headers, *, timeout):
                    if phase in ("empty", "existing") and not url.endswith("/exec"):
                        return 200, json.dumps({"id": "m1machine", "state": "started", "config": {}})
                    if url.endswith("/exec"):
                        command, _ = carried(json.loads(body)["command"], worker.files.__getitem__)
                        program = {"push": fly_exec._APPEND_PROGRAM, "launch": remote_turn._LAUNCH,
                                   "poll": remote_turn._POLL}.get(phase)
                        if len(command) > 2 and command[2] == program:
                            worker.advance(timeout)
                            raise TimeoutError("injected Fly transfer wait")
                    return original(method, url, body, headers, timeout=timeout)

                if phase == "existing":
                    request = {"engine": "claude", "argv": ["/usr/local/bin/claude"],
                               "prompt": "inspect", "files": {}, "session_key": None}
                    key = remote_turn.turn_key(request, b"snapshot")
                    transport.records.mkdir()
                    (transport.records / f"{key}.json").write_text("{}")
                fly._http = http
                with mock.patch.object(transport, "_snapshot", return_value=b"snapshot"), \
                        self.assertRaises(OracleError) as caught:
                    transport.run_turn(timeout_seconds=900)
                error = caught.exception
                self.assertEqual(error.detail["provider_started"], started)
                self.assertEqual(error.detail["leg"], "transfer")
                self.assertEqual(prt.transient_code({"code": error.code, "detail": error.detail}), expected)
                self.assertEqual(worker.launches, 1 if phase == "poll" else 0)

    def test_only_empty_images_and_transfer_timeouts_with_affirmative_evidence_qualify(self):
        for code in sorted(prt.FLY_PRE_PROVIDER_CODES):
            failure = _fly_failure(code)
            errors = [failure, {"code": "oracle.turn_timeout", "detail": failure},
                      {"code": "worker_outcome_unknown", "detail": {
                          "code": "oracle.transport_unavailable", "detail": failure}}]
            for error in errors:
                with self.subTest(error=error):
                    self.assertEqual(prt.transient_code(error), code)
                    job = _job("j", "x", error=error)
                    self.assertTrue(prt.will_retry(job, 10_000))
                    self.assertEqual(prt.retry_transient(_Jobs([job]), now=10_000)[0]["action"], "retried")
            rejected = [{**failure, "provider_started": value} for value in (True, None, 0, "false")]
            rejected += [{key: value for key, value in failure.items() if key != "provider_started"}]
            rejected += [{**failure, "leg": leg} for leg in (None, "engine_initialization", "artifact_handshake")]
            if code == "fly_exec.image_mismatch":
                rejected += [{**failure, "detail": value} for value in (
                    "Machine runs 'different-image'; hosts.json pins 'pin'", "", None)]
            for evidence in rejected:
                with self.subTest(rejected=evidence):
                    # The generic wrapper must never hide ineligible Fly evidence.
                    error = {"code": "oracle.transport_unavailable", "detail": evidence}
                    jobs = _Jobs([_job("j", "x", error=error)])
                    self.assertIsNone(prt.transient_code(error))
                    self.assertFalse(prt.will_retry(jobs.rows["j"], 10_000))
                    self.assertEqual(prt.retry_transient(jobs, now=10_000), [])
        self.assertIsNone(prt.transient_code(_fly_failure("remote.command_failed")))
        for kind in ("land", "build"):
            jobs = _Jobs([_job("j", "x", kind=kind, error=_fly_failure("fly_exec.exec_timeout"))])
            self.assertEqual(prt.retry_transient(jobs, now=10_000), [])

    def test_ordinary_backoffs_then_one_fourth_attempt_after_ten_minutes(self):
        for code in sorted(prt.FLY_PRE_PROVIDER_CODES):
            jobs = _Jobs([_job("j", "x", finished_at=1000, error=_fly_failure(code))])
            finished = 1000
            for attempt, wait in ((1, 300), (2, 900), (3, 600)):
                with self.subTest(code=code, attempt=attempt):
                    job = jobs.rows["j"]
                    self.assertTrue(prt.will_retry(job, finished))
                    self.assertEqual(prt.retry_transient(jobs, now=finished + wait - 1)[0]["action"], "waiting")
                    self.assertEqual(prt.retry_transient(jobs, now=finished + wait), [
                        {"job_id": "j", "code": code, "action": "retried", "attempt": attempt + 1}])
                    self.assertEqual(prt.retry_transient(jobs, now=finished + wait), [])
                    finished += wait + 1
                    jobs.rows["j"].update(status="error", finished_at=finished)
            self.assertEqual(jobs.reasons, [f"transient:{code}"] * 3)
            for reason in (f"transient:{code}", "owner retry", "owner anything"):
                jobs.rows["j"]["retry_reason"] = reason
                self.assertFalse(prt.will_retry(jobs.rows["j"], finished + 10000))
                for _ in range(2):
                    self.assertEqual(prt.retry_transient(jobs, now=finished + 10000)[0]["reason"],
                                     "attempts_exhausted")
            self.assertEqual(jobs.rows["j"]["attempt"], 4)

    def test_owner_labels_do_not_shorten_the_fourth_backoff_or_extend_custom_limits(self):
        for attempt in (3, 4, 8):
            jobs = _Jobs([_job("j", "x", attempt=attempt, finished_at=1000, retry_reason="owner retry",
                              error=_fly_failure("fly_exec.exec_timeout"))])
            report = prt.retry_transient(jobs, now=1599)
            self.assertEqual(report[0]["action"], "waiting" if attempt == 3 else "left")
            self.assertEqual(jobs.retried, [])
        jobs = _Jobs([_job("j", "x", attempt=2, error=_fly_failure("fly_exec.exec_timeout"))])
        self.assertEqual(prt.retry_transient(jobs, now=10000, limit=2)[0]["reason"], "attempts_exhausted")

    def test_reconciliation_must_settle_the_exact_version_without_publication(self):
        code = "fly_exec.exec_timeout"
        for outcome in ("publication_recovered", *sorted(prt.ROLLED_BACK_DISPOSITIONS), "unknown", "stale"):
            with self.subTest(outcome=outcome):
                jobs = _Jobs([_job("j", "x", error=_fly_failure(code), reconciliation_required=True)])
                original = jobs.reconcile_job

                def reconcile(job_id, *, expected_version):
                    original(job_id, expected_version=expected_version)
                    if outcome == "stale":
                        jobs.rows[job_id]["version"] += 1
                    return {"disposition": "fenced_without_proposal" if outcome == "stale" else outcome}

                jobs.reconcile_job = reconcile
                prt.retry_transient(jobs, now=10000)
                self.assertEqual(jobs.reconciled, [("j", 7)])
                self.assertEqual(jobs.retried, [])


class RetryTransientTest(unittest.TestCase):
    def test_sweep_records_automatic_attribution_on_the_retry_version(self):
        from tests.test_planning_jobs import _NativeRetryFixture

        with _NativeRetryFixture() as fixture:
            first = fixture.jobs.get('job')
            # Past the backoff that follows the failure (BackoffTest covers it).
            self.assertEqual(prt.retry_transient(fixture.jobs, now=time.time() + 3600), [
                {'job_id': 'job', 'code': 'oracle.transport_unavailable', 'action': 'retried', 'attempt': 2}])
            retried = fixture.jobs.get('job')
            self.assertEqual(retried['version'], first['version'] + 1)
            for view in (retried, retried['attempts'][-1], fixture.jobs.snapshot()[0]):
                self.assertTrue(view['auto_retry'])
                self.assertEqual(view['retry_kind'], 'auto')
                self.assertEqual(view['retry_reason'], 'transient:oracle.transport_unavailable')
                self.assertEqual(view['retry_actor'], 'acting-principal')

    def test_an_owner_retry_does_not_spend_the_automatic_budget(self):
        rows = [_job("hand", "oracle.transport_unavailable", attempt=3, retry_reason="owner retry"),
                _job("auto", "oracle.transport_unavailable", attempt=3, retry_reason="transient:oracle.transport_unavailable")]
        jobs = _Jobs(rows)
        report = prt.retry_transient(jobs)
        self.assertEqual([(row["job_id"], row["action"]) for row in report],
                         [("hand", "retried"), ("auto", "left")])
        self.assertEqual(jobs.retried, [("hand", 7)])

    def test_a_restart_fenced_job_with_no_cause_is_retried_like_a_transient_loss(self):
        # A core self-release mid-plan leaves worker_outcome_unknown with an
        # empty detail; the request is intact and nothing was proposed.
        rows = [_job("fenced", "worker_outcome_unknown"),
                {**_job("fenced-blank", "worker_outcome_unknown"),
                 "error": {"code": "worker_outcome_unknown", "detail": ""}, "reconciliation_required": True},
                {**_job("refused", "x"), "error": {"code": "worker_outcome_unknown",
                 "detail": {"code": "oracle.spec_readiness_blocked", "detail": "..."}}}]
        jobs = _Jobs(rows)
        report = prt.retry_transient(jobs)
        self.assertEqual([(row["job_id"], row["action"]) for row in report],
                         [("fenced", "retried"), ("fenced-blank", "retried")])
        self.assertEqual(jobs.reconciled, [("fenced-blank", 7)])
        self.assertEqual(jobs.retried, [("fenced", 7), ("fenced-blank", 8)])
        self.assertEqual(jobs.rows["refused"]["status"], "error")

    def test_a_lost_storage_race_is_retried_but_another_storage_error_is_not(self):
        race = {"code": "worker_outcome_unknown",
                "detail": {"code": "StorageError", "detail": "storage.fenced_snapshot_changed"}}
        other = {"code": "worker_outcome_unknown",
                 "detail": {"code": "StorageError", "detail": "storage.planning_attempt_required"}}
        jobs = _Jobs([{**_job("race", "x", kind="plan_queued_idea"), "error": race, "reconciliation_required": True},
                      {**_job("other", "x", kind="plan_queued_idea"), "error": other}])
        report = prt.retry_transient(jobs)
        self.assertEqual(report, [{"job_id": "race", "code": "storage.fenced_snapshot_changed",
                                   "action": "retried", "attempt": 2}])
        self.assertEqual(jobs.reconciled, [("race", 7)])
        self.assertEqual(jobs.rows["other"]["status"], "error")

    def test_a_database_wait_is_reconciled_then_retried(self):
        # 2026-11-14: an owner's reply lost a 29 s journal-head lock and waited
        # 12 hours for a person; the stored error is the live one.
        lock = {"code": "worker_outcome_unknown",
                "detail": {"code": "LockNotAvailable", "detail": "canceling statement due to lock timeout"}}
        statement = {"code": "worker_outcome_unknown",
                     "detail": {"code": "QueryCanceled", "detail": "canceling statement due to statement timeout"}}
        unrelated = {"code": "worker_outcome_unknown", "detail": {"code": "TypeError", "detail": "bad"}}
        jobs = _Jobs([{**_job("lock", "x", kind="reply"), "error": lock, "reconciliation_required": True},
                      {**_job("statement", "x", kind="plan_queued_idea"), "error": statement,
                       "reconciliation_required": True},
                      {**_job("defect", "x", kind="reply"), "error": unrelated, "reconciliation_required": True}])
        self.assertTrue(prt.will_retry(jobs.rows["lock"], 1.0))
        self.assertFalse(prt.will_retry(jobs.rows["defect"], 1.0))
        report = prt.retry_transient(jobs, now=10_000.0)
        self.assertEqual(report, [
            {"job_id": "lock", "code": "LockNotAvailable", "action": "retried", "attempt": 2},
            {"job_id": "statement", "code": "QueryCanceled", "action": "retried", "attempt": 2}])
        self.assertEqual(jobs.reconciled, [("lock", 7), ("statement", 7)])
        self.assertEqual(jobs.retried, [("lock", 8), ("statement", 8)])
        self.assertEqual(jobs.rows["defect"]["status"], "error")
        # The class name alone, without a fenced worker, is not a transient code.
        self.assertIsNone(prt.transient_code({"code": "LockNotAvailable"}))

    def test_transient_codes_retry_once_per_sweep_up_to_the_limit(self):
        jobs = _Jobs([_job("a", "oracle.transport_unavailable", nested=True),
                      _job("b", "fly_exec.api_failed"),
                      _job("c", "oracle.transport_unavailable", attempt=3, nested=True),
                      _job("d", "planning.reconciled_without_proposal")])  # fenced by a restart
        report = prt.retry_transient(jobs)
        self.assertEqual(jobs.retried, [("a", 7), ("b", 7), ("d", 7)])
        self.assertEqual([(r["job_id"], r["action"]) for r in report],
                         [("a", "retried"), ("b", "retried"), ("c", "left"), ("d", "retried")])
        self.assertEqual(report[2]["reason"], "attempts_exhausted")

    def test_turn_shape_invalid_is_requeued_once_then_left_for_a_human(self):
        jobs = _Jobs([_job("a", "oracle.turn_shape_invalid"),
                      _job("b", "oracle.transport_unavailable", nested=True)])
        report = prt.retry_transient(jobs)
        self.assertEqual(jobs.retried, [("a", 7), ("b", 7)])
        self.assertEqual(report[0], {"job_id": "a", "code": "oracle.turn_shape_invalid",
                                     "action": "retried", "attempt": 2})
        # The retried turn fails the same way again: no second automatic retry,
        # while the other codes still run up to MAX_AUTOMATIC_ATTEMPTS.
        for job_id in ("a", "b"):
            jobs.rows[job_id] = {**jobs.rows[job_id], "status": "error"}
        report = prt.retry_transient(jobs)
        self.assertEqual(jobs.retried, [("a", 7), ("b", 7), ("b", 7)])
        self.assertEqual([(r["job_id"], r["action"], r.get("reason")) for r in report],
                         [("a", "left", "attempts_exhausted"), ("b", "retried", None)])
        self.assertEqual(jobs.rows["a"]["attempt"], 2)
        self.assertEqual(jobs.rows["b"]["attempt"], 3)
        self.assertEqual(prt.MAX_AUTOMATIC_ATTEMPTS, 3)

    def test_a_recent_readiness_refusal_is_retried_once_then_left_for_a_person(self):
        now = 10 * prt.READINESS_RETRY_WINDOW_SECONDS
        recent = now - prt.BACKOFF_SECONDS[0] - 1
        jobs = _Jobs([_job("fresh", "oracle.spec_readiness_blocked", finished_at=recent),
                      _job("old", "oracle.spec_readiness_blocked",
                           finished_at=now - prt.READINESS_RETRY_WINDOW_SECONDS - 1)])
        self.assertTrue(prt.will_retry(jobs.rows["fresh"], now))
        self.assertFalse(prt.will_retry(jobs.rows["old"], now))
        report = prt.retry_transient(jobs, now=now)
        self.assertEqual(report, [{"job_id": "fresh", "code": "oracle.spec_readiness_blocked",
                                   "action": "retried", "attempt": 2}])
        jobs.rows["fresh"] = {**jobs.rows["fresh"], "status": "error"}
        self.assertFalse(prt.will_retry(jobs.rows["fresh"], now))
        self.assertEqual(prt.retry_transient(jobs, now=now)[0]["reason"], "attempts_exhausted")
        self.assertEqual(jobs.retried, [("fresh", 7)])

    def test_a_refusal_answered_by_a_later_success_is_not_retried(self):
        now = 10 * prt.READINESS_RETRY_WINDOW_SECONDS
        refused_at = now - prt.BACKOFF_SECONDS[0] - 60
        conversation = {"type": "conversation", "id": "c-1"}
        jobs = _Jobs([
            _job("refused", "oracle.spec_readiness_blocked", finished_at=refused_at, association=conversation),
            _job("resent", "x", status="done", finished_at=refused_at + 30, association=conversation),
            _job("other", "oracle.spec_readiness_blocked", finished_at=refused_at,
                 association={"type": "conversation", "id": "c-2"})])
        self.assertEqual([row["job_id"] for row in prt.retry_transient(jobs, now=now)], ["other"])
        self.assertEqual(jobs.retried, [("other", 7)])

    def test_planner_refusals_and_other_kinds_are_left_alone(self):
        # finished_at 1.0 puts the readiness refusal far outside its retry window.
        jobs = _Jobs([_job("p", "oracle.spec_readiness_blocked"),
                      _job("q", "oracle.reply_schema_invalid", nested=True),
                      _job("r", "oracle.transport_unavailable", kind="land", nested=True),
                      _job("s", "oracle.transport_unavailable", status="running", nested=True)])
        self.assertEqual(prt.retry_transient(jobs), [])
        self.assertEqual(jobs.retried, [])

    def test_reconciliation_runs_first_and_a_recovered_publication_is_not_retried(self):
        jobs = _Jobs([_job("a", "oracle.transport_unavailable", nested=True, reconciliation_required=True)])
        report = prt.retry_transient(jobs)
        self.assertEqual(jobs.reconciled, [("a", 7)])
        self.assertEqual(jobs.retried, [("a", 8)], "the retry uses the post-reconcile version")
        self.assertEqual(report[0]["action"], "retried")
        jobs = _Jobs([_job("b", "oracle.transport_unavailable", nested=True, reconciliation_required=True)])
        jobs.reconcile_job = lambda job_id, *, expected_version: {"disposition": "publication_recovered"}
        report = prt.retry_transient(jobs)
        self.assertEqual(jobs.retried, [])
        self.assertEqual(report[0]["action"], "reconciled")

    def test_a_refused_retry_never_stops_the_sweep(self):
        jobs = _Jobs([_job("a", "fly_exec.api_failed"), _job("b", "fly_exec.api_failed")])
        original = jobs.retry

        def retry(job_id, **kwargs):
            if job_id == "a":
                raise RuntimeError("storage.job_retry_version_conflict")
            return original(job_id, **kwargs)
        jobs.retry = retry
        report = prt.retry_transient(jobs)
        self.assertEqual([(r["job_id"], r["action"]) for r in report], [("a", "left"), ("b", "retried")])


class TickTest(unittest.TestCase):
    def test_tick_runs_every_five_minutes_and_never_raises(self):
        jobs = _Jobs([_job("a", "fly_exec.api_failed")])
        supervisor = SimpleNamespace(jobs=jobs)
        clock = [100.0]
        self.assertEqual(len(prt.retry_transient_tick(supervisor, clock=lambda: clock[0])), 1)
        clock[0] += 10
        self.assertIsNone(prt.retry_transient_tick(supervisor, clock=lambda: clock[0]))
        clock[0] += prt.TICK_SECONDS
        jobs.snapshot = lambda: (_ for _ in ()).throw(RuntimeError("db down"))
        self.assertIsNone(prt.retry_transient_tick(supervisor, clock=lambda: clock[0]))
        self.assertIsNone(prt.retry_transient_tick(SimpleNamespace(), clock=lambda: clock[0]))


    def test_tick_does_not_print_a_job_left_for_exhausting_its_attempts(self):
        import contextlib
        import io
        jobs = _Jobs([_job("spent", "fly_exec.api_failed", attempt=3), _job("new", "fly_exec.api_failed")])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            report = prt.retry_transient_tick(SimpleNamespace(jobs=jobs), clock=lambda: 100.0)
        self.assertEqual([(row["job_id"], row["action"]) for row in report],
                         [("spent", "left"), ("new", "retried")])
        self.assertEqual(out.getvalue(), "planning retry_transient: new=retried\n")


class BackoffTest(unittest.TestCase):
    """2026-10-30: failing planning jobs were requeued at once and held the release."""

    def test_a_failed_job_waits_five_then_fifteen_minutes(self):
        now = 10_000.0
        cases = [(1, now - 60, "waiting"), (1, now - 400, "retried"),
                 (2, now - 400, "waiting"), (2, now - 1000, "retried")]
        for attempt, finished, action in cases:
            with self.subTest(attempt=attempt, age=now - finished):
                jobs = _Jobs([_job("j", "oracle.transport_unavailable", attempt=attempt,
                                   finished_at=finished)])
                [row] = prt.retry_transient(jobs, now=now)
                self.assertEqual(row["action"], action)
                self.assertEqual(bool(jobs.retried), action == "retried")


def _turn_failed(detail, *wrappers):
    """An oracle.turn_failed error, wrapped outermost-last as the planning worker stores it."""
    error = {"code": "oracle.turn_failed", "detail": detail}
    for code in wrappers:
        error = {"code": code, "detail": error}
    return error


class RateLimitedRetryTest(unittest.TestCase):
    """A Codex turn refused with HTTP 429 is retried; other provider limits are not."""

    TOO_MANY = "ERROR: unexpected status 429 Too Many Requests: Rate limit reached for requests"

    def test_a_429_turn_failure_is_rate_limited_bare_or_wrapped(self):
        unknown, unavailable = "worker_outcome_unknown", "oracle.transport_unavailable"
        cases = (({"exit": 1, "stderr": self.TOO_MANY, "stream": ""}, (unknown,)),
                 ({"exit": 1, "stderr": "", "stream": self.TOO_MANY}, (unknown,)),
                 (self.TOO_MANY, ()), (self.TOO_MANY, (unavailable,)),
                 ({"exit": 1, "stream": "HTTP 429"}, (unavailable, unknown)))
        for detail, wrappers in cases:
            with self.subTest(detail=detail, wrappers=wrappers):
                self.assertEqual(prt.transient_code(_turn_failed(detail, *wrappers)), prt.RATE_LIMITED)

    def test_other_turn_failures_and_limits_without_a_429_are_not_transient(self):
        texts = ("error: exit status 1: thread panicked", "You've hit your usage limit. Try again at 6:00 PM",
                 "429 Too Many Requests: you've hit your usage limit", "insufficient_quota: quota exceeded",
                 "Rate limit exceeded, please slow down", "Too Many Requests", "")
        for text in texts:
            for detail in ({"exit": 1, "stderr": text, "stream": text}, text):
                with self.subTest(text=text, detail=type(detail).__name__):
                    self.assertIsNone(prt.transient_code(_turn_failed(detail, "worker_outcome_unknown")))
        other = {"code": "worker_outcome_unknown", "detail": {"code": "oracle.turn_timeout", "detail": self.TOO_MANY}}
        outer = _turn_failed(self.TOO_MANY, "oracle.turn_timeout")
        for error in (other, outer, {"code": "oracle.turn_failed", "detail": {"stderr": 429}}):
            self.assertIsNone(prt.transient_code(error))

    def test_a_rate_limited_job_waits_five_then_fifteen_minutes_for_at_most_three_attempts(self):
        error = _turn_failed({"exit": 1, "stderr": self.TOO_MANY, "stream": ""}, "worker_outcome_unknown")
        now = 10_000.0
        cases = [(1, now - 299, "waiting"), (1, now - 301, "retried"),
                 (2, now - 899, "waiting"), (2, now - 901, "retried"), (3, now - 1000, "left")]
        for attempt, finished, action in cases:
            with self.subTest(attempt=attempt, age=now - finished):
                jobs = _Jobs([{**_job("j", "x", attempt=attempt, finished_at=finished),
                               "error": error, "reconciliation_required": True}])
                self.assertEqual(prt.will_retry(jobs.rows["j"], now), attempt < prt.MAX_AUTOMATIC_ATTEMPTS)
                [row] = prt.retry_transient(jobs, now=now)
                self.assertEqual((row["code"], row["action"]), (prt.RATE_LIMITED, action))
                if action == "retried":
                    self.assertEqual(row["attempt"], attempt + 1)
                    self.assertEqual(jobs.reconciled, [("j", 7)], "reconciled before the retry")
                    self.assertEqual(jobs.retried, [("j", 8)])
                    self.assertEqual(jobs.reasons, ["transient:oracle.rate_limited"])
                else:
                    self.assertEqual((jobs.reconciled, jobs.retried), ([], []))
                if action == "left":
                    self.assertEqual(row["reason"], "attempts_exhausted")

    def test_a_turn_failure_without_a_429_is_left_for_a_person(self):
        error = _turn_failed({"exit": 1, "stderr": "You've hit your usage limit", "stream": ""},
                             "worker_outcome_unknown")
        jobs = _Jobs([{**_job("j", "x"), "error": error, "reconciliation_required": True}])
        self.assertFalse(prt.will_retry(jobs.rows["j"], 10_000.0))
        self.assertEqual(prt.retry_transient(jobs, now=10_000.0), [])
        self.assertEqual((jobs.reconciled, jobs.retried), ([], []))


class BreakerTest(unittest.TestCase):
    """Plan A4, 2026-10-30: three transient failures in 30 minutes on one
    engine stop new planning there; one sweep retry per engine is the probe."""

    @staticmethod
    def failing(engine, count, now, code="oracle.transport_unavailable"):
        return [_job(f"{engine}{n}", code, finished_at=now - 400 - 60 * n, meta={"engine": engine})
                for n in range(count)]

    def test_three_transient_failures_in_the_window_open_the_breaker(self):
        from agentos.planning_breaker import open_breakers
        now = 10_000.0
        failing = self.failing("claude", 3, now)
        self.assertEqual(set(open_breakers(failing, now=now)), {"claude"})
        success = _job("ok", "none", status="done", finished_at=now - 30, meta={"engine": "claude"}, error=None)
        self.assertEqual(open_breakers(failing + [success], now=now), {}, "a success closes it")
        self.assertEqual(open_breakers(failing, now=now + 1800), {}, "the window runs out")
        self.assertEqual(open_breakers(self.failing("claude", 2, now) + self.failing("codex", 2, now), now=now),
                         {}, "two failures per engine are not three")
        self.assertEqual(open_breakers(self.failing("claude", 3, now, "oracle.proposal_incomplete"), now=now),
                         {}, "a content failure is not an outage")

    def test_an_open_breaker_lets_the_sweep_retry_one_job_per_engine(self):
        now = 10_000.0
        jobs = _Jobs(self.failing("claude", 3, now) + self.failing("codex", 1, now))
        report = prt.retry_transient(jobs, now=now)
        self.assertEqual(sorted((row["job_id"][:5], row["action"]) for row in report),
                         [("claud", "retried"), ("claud", "waiting"), ("claud", "waiting"), ("codex", "retried")])
        self.assertEqual({row["reason"] for row in report if row["action"] == "waiting"}, {"breaker_open"})


if __name__ == "__main__":
    unittest.main()
