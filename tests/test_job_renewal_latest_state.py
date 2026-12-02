"""Job lease renewals update the current row only, on a disposable cluster.

A renewal observes the live lease. It advances the job's version and lease
and appends no journal fact, so it never waits for the workspace
commit-order lock that every lifecycle change takes. Lifecycle changes keep
their journal facts and ordering; history, recovery and audit readers accept
both legacy heartbeat facts and journal-free renewals.

Required pre-landing host proof: this module is registered in a canonical
lane of tests/gate_manifest.json. PostgreSQL 18 is required; a missing
installation is an error, never a skip (tests/native_case.py).
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
from uuid import uuid4

import psycopg

from agentos.storage import journal, recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import (Database, Scope, StorageError, require_project,
                                      require_job_renewal)
from agentos.storage.job_history import comparison, record, renewed_since
from agentos.storage.jobs import JobStore
from agentos.storage.job_views import JobViews
from agentos.storage.planning_attempt import PlanningAttempt
from agentos.storage.planning_reconciliation import RECOVERY_QUERY, restart_fenced
from agentos.storage.planning_worker import DISPATCHED, guard_dispatch
from tests.native_case import NativeCase, refuse_sqlite_graph
from tests.factories import NativeGraphCase
from tests.support import wait_until
import tests.test_planning_jobs as planning_jobs

LIFECYCLE_KINDS = {"job.accepted", "job.started", "job.dispatch_guarded", "job.renewed"}


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def legacy_renew(database, scope, project, job_id, token, seconds=300):
    """The renewal before this change: one job.renewed fact under the commit-order lock."""
    with database.transaction(scope) as conn:
        require_project(conn, scope, project, write=True)
        conn.execute("UPDATE jobs SET version=version+1,lease_until=clock_timestamp()+%s*interval '1 second' "
                     "WHERE workspace_id=%s AND id=%s AND claim_token=%s",
                     (seconds, scope.workspace, job_id, token))
        return record(conn, scope, project, job_id, "job.renewed")


class _RenewalCase(NativeCase):
    def setUp(self):
        super().setUp()
        self.blobs = BlobStore(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.store = JobStore(self.database, self.blobs)

    def claimed(self, job_id, kind="fixture", lease_seconds=300):
        self.store.accept(self.scope, self.project, job_id=job_id, kind=kind, request={"idea_text": job_id})
        return self.store.claim(self.scope, self.project, job_id, expected_version=0, lease_seconds=lease_seconds)

    def journal(self):
        """(journal rows, journal-head position) of this workspace."""
        rows = self.admin.execute("SELECT count(*) FROM agentos.journal WHERE workspace_id=%s",
                                  (self.scope.workspace,)).fetchone()[0]
        head = self.admin.execute("SELECT position FROM agentos.journal_heads WHERE workspace_id=%s",
                                  (self.scope.workspace,)).fetchone()[0]
        return rows, head

    def lease(self, job_id):
        return self.admin.execute(
            "SELECT version,lease_until,claim_token,current_attempt,source_position,result_ref "
            "FROM agentos.jobs WHERE workspace_id=%s AND id=%s", (self.scope.workspace, job_id)).fetchone()

    def durable(self, job_id):
        return self.journal(), self.lease(job_id)

    def facts(self, job_id):
        return self.admin.execute("SELECT version,kind,position FROM agentos.journal WHERE workspace_id=%s "
                                  "AND stream=%s ORDER BY position", (self.scope.workspace, f"job:{job_id}")).fetchall()

    def fact_at(self, position):
        return self.admin.execute("SELECT stream,kind FROM agentos.journal WHERE workspace_id=%s AND position=%s",
                                  (self.scope.workspace, position)).fetchone()

    def lapse(self, job_id):
        """Move the lease into the past; only the administrator connection may."""
        self.admin.execute("UPDATE agentos.jobs SET lease_until=clock_timestamp()-interval '1 second' "
                           "WHERE workspace_id=%s AND id=%s", (self.scope.workspace, job_id))

    def audit(self):
        report = recovery.verify(self.admin, self.scope.workspace, self.blobs)
        self.assertTrue(report["jobs"]["equal"], report["jobs"])
        self.assertTrue(report["healthy"])
        return report["jobs"]

    def wait_for_lock_wait(self, fragment):
        """Block until another backend of this database waits on a lock in a statement with ``fragment``."""
        wait_until(lambda: self.admin.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
            "AND wait_event_type='Lock' AND query LIKE %s", (f"%{fragment}%",)).fetchone()[0],
            timeout=10, interval=0.02, describe=f"no backend waited on a lock in {fragment!r}")

    def assert_refused(self, job_id, renew, error=StorageError, pattern="job_lease_lost"):
        before = self.durable(job_id)
        with self.assertRaisesRegex(error, pattern):
            renew()
        self.assertEqual(self.durable(job_id), before)


class RenewalLatestStateTest(_RenewalCase):
    def test_repeated_renewals_persist_the_latest_lease_without_journal_rows(self):
        claim = self.claimed("steady")
        started = self.lease("steady")
        journal = self.journal()
        renewals = [self.store.renew(self.scope, self.project, "steady", claim["token"], lease_seconds=600 + n)
                    for n in range(5)]
        self.assertEqual(self.journal(), journal)
        self.assertEqual([row["version"] for row in renewals], list(range(started[0] + 1, started[0] + 6)))
        current = self.lease("steady")
        self.assertEqual((current[0], current[1]), (renewals[-1]["version"], renewals[-1]["lease_until"]))
        self.assertGreater(current[1], started[1])
        self.assertEqual((current[2], current[3]), (claim["token"], 1))
        for row in renewals:
            self.assertEqual(set(row), {"current_attempt", "version", "lease_until", "source_position"})
            self.assertEqual(row["source_position"], started[4])
            self.assertEqual(self.fact_at(row["source_position"]), ("job:steady", "job.started"))
        job = self.store.get(self.scope, self.project, "steady")
        self.assertEqual((job["status"], job["version"], job["lease_until"]),
                         ("running", renewals[-1]["version"], renewals[-1]["lease_until"]))

    def test_a_renewal_commits_while_another_transaction_holds_the_journal_head(self):
        claim = self.claimed("heartbeat")
        self.store.accept(self.scope, self.project, job_id="lifecycle", kind="fixture", request={"n": 1})
        rows, head = self.journal()
        holder = psycopg.connect(self.dsn)
        self.addCleanup(holder.close)
        holder.execute("SELECT position FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE",
                       (self.scope.workspace,))
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                lifecycle = pool.submit(self.store.claim, self.scope, self.project, "lifecycle", expected_version=0)
                self.wait_for_lock_wait("journal_heads")
                renewed = pool.submit(self.store.renew, self.scope, self.project, "heartbeat",
                                      claim["token"]).result(timeout=10)
                self.assertFalse(lifecycle.done(), "a lifecycle change must queue behind the journal head")
                self.assertEqual(self.lease("heartbeat")[0], renewed["version"])
            finally:
                holder.rollback()
            started = lifecycle.result(timeout=10)
        self.assertEqual(self.journal(), (rows + 1, head + 1))
        self.assertEqual(self.facts("lifecycle")[-1][:2], (started["version"], "job.started"))

    def test_absent_and_invalid_renewals_are_refused_without_a_lease(self):
        claim = self.claimed("valid")
        journal = self.journal()
        with self.assertRaisesRegex(StorageError, "job_lease_lost"):
            self.store.renew(self.scope, self.project, "absent", claim["token"])
        self.assertIsNone(self.lease("absent"))
        for seconds in (0, 3601, True, 1.5):
            with self.subTest(seconds=seconds):
                self.assert_refused("valid", lambda: self.store.renew(
                    self.scope, self.project, "valid", claim["token"], lease_seconds=seconds),
                    ValueError, "invalid_job_claim")
        self.assert_refused("valid", lambda: self.store.renew(
            self.scope, self.project, "valid", uuid4()))
        self.store.accept(self.scope, self.project, job_id="queued", kind="fixture", request={"n": 2})
        self.assert_refused("queued", lambda: self.store.renew(self.scope, self.project, "queued", claim["token"]))
        self.assertEqual(self.journal()[0], journal[0] + 1)

    def test_expired_finished_and_cross_project_renewals_are_refused(self):
        claim = self.claimed("expired")
        self.lapse("expired")
        self.assert_refused("expired", lambda: self.store.renew(self.scope, self.project, "expired", claim["token"]))
        self.assertEqual(self.store.expire(self.scope, self.project), 1)
        self.assert_refused("expired", lambda: self.store.renew(self.scope, self.project, "expired", claim["token"]))
        finished = self.claimed("finished")
        self.store.finish(self.scope, self.project, "finished", finished["token"], result={"ok": True})
        self.assert_refused("finished", lambda: self.store.renew(
            self.scope, self.project, "finished", finished["token"]))
        live = self.claimed("live")
        self.assert_refused("live", lambda: self.store.renew(self.scope, self.private, "live", live["token"]))

    def test_unauthorized_and_revoked_principals_cannot_renew(self):
        claim = self.claimed("guarded")
        reader = JobStore(self.database, self.blobs)
        self.assert_refused("guarded", lambda: reader.renew(Scope(self.scope.workspace, self.reader), self.project,
                                                            "guarded", claim["token"]), psycopg.Error, "project_forbidden")
        person = self.identities.person(self.scope.workspace, "writer")
        writer = self.identities.principal(self.scope.workspace, person, provider="fixture", subject="writer")
        self.identities.membership(self.scope.workspace, self.project, writer, "writer")
        writer_scope = Scope(self.scope.workspace, writer)
        journal = self.journal()
        self.store.renew(writer_scope, self.project, "guarded", claim["token"])
        self.assertEqual(self.journal(), journal)
        self.identities.revoke(self.scope.workspace, writer)
        self.assert_refused("guarded", lambda: self.store.renew(writer_scope, self.project, "guarded", claim["token"]),
                            psycopg.Error, "principal_unavailable")

    def test_superseded_and_restore_fenced_claims_cannot_be_renewed(self):
        first = self.claimed("superseded")
        self.lapse("superseded")
        self.store.expire(self.scope, self.project)
        version = self.store.get(self.scope, self.project, "superseded")["version"]
        self.store.retry(self.scope, self.project, "superseded", expected_version=version, reason="fixture",
                         reconciliation={"safe_to_retry": True, "evidence": "fixture"})
        second = self.store.claim(self.scope, self.project, "superseded", expected_version=version + 1)
        self.assert_refused("superseded", lambda: self.store.renew(
            self.scope, self.project, "superseded", first["token"]))
        self.assertEqual(self.store.renew(self.scope, self.project, "superseded", second["token"])["current_attempt"], 2)
        fenced = self.claimed("fenced")
        self.store.renew(self.scope, self.project, "fenced", fenced["token"])
        recovery.fence_project(self.database, self.scope, self.project, reason="restore fixture")
        self.assert_refused("fenced", lambda: self.store.renew(self.scope, self.project, "fenced", fenced["token"]))
        self.assertEqual(self.facts("fenced")[-1][1], "job.expired")
        self.audit()

    def test_a_renewal_waiting_on_a_finish_cannot_extend_the_finished_job(self):
        from agentos.storage import landing_continuation
        claim = self.claimed("racing")
        holding, release = threading.Event(), threading.Event()
        enqueue = landing_continuation.enqueue

        def paused(*args, **kwargs):
            holding.set()
            self.assertTrue(release.wait(10))
            return enqueue(*args, **kwargs)
        with mock.patch.object(landing_continuation, "enqueue", paused), ThreadPoolExecutor(max_workers=2) as pool:
            finishing = pool.submit(self.store.finish, self.scope, self.project, "racing", claim["token"],
                                    result={"ok": True})
            self.assertTrue(holding.wait(10))
            renewing = pool.submit(self.store.renew, self.scope, self.project, "racing", claim["token"])
            try:
                self.wait_for_lock_wait("FOR NO KEY UPDATE")
            finally:
                release.set()
            finishing.result(timeout=10)
            with self.assertRaisesRegex(StorageError, "job_lease_lost"):
                renewing.result(timeout=10)
        job = self.store.get(self.scope, self.project, "racing")
        last = self.facts("racing")[-1]
        self.assertEqual((job["status"], job["version"], job["source_position"]), ("done", last[0], last[2]))
        self.assertEqual(last[1], "job.finished")
        self.audit()

    def test_a_renewal_waiting_on_an_expiry_cannot_resurrect_the_claim(self):
        import agentos.storage.jobs as jobs_module
        claim = self.claimed("lapsing")
        self.lapse("lapsing")
        holding, release = threading.Event(), threading.Event()
        original = jobs_module.record

        def paused(conn, scope, project, job_id, kind, detail=None):
            if kind == "job.expired":
                holding.set()
                self.assertTrue(release.wait(10))
            return original(conn, scope, project, job_id, kind, detail)
        with mock.patch.object(jobs_module, "record", paused), ThreadPoolExecutor(max_workers=2) as pool:
            expiring = pool.submit(self.store.expire, self.scope, self.project)
            self.assertTrue(holding.wait(10))
            renewing = pool.submit(self.store.renew, self.scope, self.project, "lapsing", claim["token"])
            try:
                self.wait_for_lock_wait("FOR NO KEY UPDATE")
            finally:
                release.set()
            self.assertEqual(expiring.result(timeout=10), 1)
            with self.assertRaisesRegex(StorageError, "job_lease_lost"):
                renewing.result(timeout=10)
        job = self.store.get(self.scope, self.project, "lapsing")
        self.assertEqual((job["status"], job["claim_token"], job["version"]),
                         ("error", None, self.facts("lapsing")[-1][0]))
        self.audit()

    def test_a_renewal_before_expiry_keeps_the_claim_and_concurrent_renewals_all_count(self):
        claim = self.claimed("busy")
        version = self.lease("busy")[0]
        journal = self.journal()
        barrier = threading.Barrier(4, timeout=10)

        def renew(_):
            barrier.wait()
            return self.store.renew(self.scope, self.project, "busy", claim["token"])["version"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            versions = sorted(pool.map(renew, range(4)))
        self.assertEqual(versions, list(range(version + 1, version + 5)))
        self.assertEqual(self.store.expire(self.scope, self.project), 0)
        self.assertEqual((self.lease("busy")[0], self.lease("busy")[2]), (version + 4, claim["token"]))
        self.assertEqual(self.journal(), journal)

    def test_the_observation_check_keeps_the_established_lock_order(self):
        claim = self.claimed("ordered")
        with self.database.transaction(self.scope) as conn:
            require_job_renewal(conn, self.scope, self.project)
            with self.assertRaisesRegex(StorageError, "observation_before_commit_order"):
                require_project(conn, self.scope, self.project, write=True)
        with self.database.read_snapshot(self.scope) as conn, \
                self.assertRaisesRegex(StorageError, "read_snapshot_write_forbidden"):
            require_job_renewal(conn, self.scope, self.project)
        # Inside a writer transaction a renewal keeps the commit-order lock it already holds.
        journal = self.journal()
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project, write=True)
            renewed = self.store.renew(self.scope, self.project, "ordered", claim["token"])
        self.assertEqual((self.journal(), self.lease("ordered")[0]), (journal, renewed["version"]))

    def test_stale_runtime_epoch_is_refused_even_with_a_live_job_token(self):
        from types import SimpleNamespace
        from agentos.storage.process_registry import fence
        from agentos.storage.startup_reconcile import epoch_graph

        claim = self.claimed("epoch")
        service = SimpleNamespace(graph=self.graph, registry=SimpleNamespace(host=uuid4(), epoch=0))
        bound = JobStore(epoch_graph(service).database, self.blobs)
        bound.renew(self.scope, self.project, "epoch", claim["token"])
        with self.database.transaction(self.scope) as conn:
            fence(conn, self.scope, self.project, reason="fixture epoch advance")
        self.assertEqual(self.lease("epoch")[2], claim["token"])
        self.assert_refused("epoch", lambda: bound.renew(self.scope, self.project, "epoch", claim["token"]),
                            pattern="startup_worker_fenced")
        self.audit()

    def test_an_expiry_candidate_is_rechecked_after_a_concurrent_renewal(self):
        claim = self.claimed("expiry-candidate")
        old_until = self.admin.execute(
            "UPDATE agentos.jobs SET lease_until=clock_timestamp()+interval '2 seconds' "
            "WHERE workspace_id=%s AND id=%s RETURNING lease_until",
            (self.scope.workspace, "expiry-candidate")).fetchone()[0]
        transaction = self.database.transaction
        holding, release = threading.Event(), threading.Event()

        @contextmanager
        def pause_after_write(*args, **kwargs):
            with transaction(*args, **kwargs) as conn:
                yield conn
                if threading.current_thread().name == "fixture-expiry-candidate":
                    holding.set()
                    self.assertTrue(release.wait(10))

        def renew():
            threading.current_thread().name = "fixture-expiry-candidate"
            return self.store.renew(self.scope, self.project, "expiry-candidate", claim["token"])

        with mock.patch.object(self.database, "transaction", pause_after_write), ThreadPoolExecutor(max_workers=2) as pool:
            renewing = pool.submit(renew)
            self.assertTrue(holding.wait(10))
            try:
                wait_until(lambda: self.admin.execute("SELECT clock_timestamp()>%s", (old_until,)).fetchone()[0],
                           timeout=10, interval=0.02, describe="the original lease did not expire")
                expiring = pool.submit(self.store.expire, self.scope, self.project)
                self.wait_for_lock_wait("UPDATE jobs SET version")
            finally:
                release.set()
            renewed = renewing.result(timeout=10)
            self.assertEqual(expiring.result(timeout=10), 0)
        job = self.store.get(self.scope, self.project, "expiry-candidate")
        self.assertEqual((job["status"], job["claim_token"], job["lease_until"]),
                         ("running", claim["token"], renewed["lease_until"]))
        self.audit()

    def test_renewal_rolls_back_when_the_transaction_exit_fails(self):
        claim = self.claimed("rollback")
        transaction = self.database.transaction

        @contextmanager
        def fail_after_write(*args, **kwargs):
            with transaction(*args, **kwargs) as conn:
                yield conn
                raise StorageError("fixture.rollback")

        with mock.patch.object(self.database, "transaction", fail_after_write):
            self.assert_refused("rollback", lambda: self.store.renew(
                self.scope, self.project, "rollback", claim["token"]), pattern="fixture.rollback")

    def test_a_committed_renewal_precedes_a_waiting_finish(self):
        claim = self.claimed("renew-first")
        transaction = self.database.transaction
        holding, release = threading.Event(), threading.Event()

        @contextmanager
        def pause_after_write(*args, **kwargs):
            with transaction(*args, **kwargs) as conn:
                yield conn
                if threading.current_thread().name == "fixture-renew-first":
                    holding.set()
                    self.assertTrue(release.wait(10))

        def renew():
            threading.current_thread().name = "fixture-renew-first"
            return self.store.renew(self.scope, self.project, "renew-first", claim["token"])

        with mock.patch.object(self.database, "transaction", pause_after_write), ThreadPoolExecutor(max_workers=2) as pool:
            renewing = pool.submit(renew)
            self.assertTrue(holding.wait(10))
            finishing = pool.submit(self.store.finish, self.scope, self.project, "renew-first",
                                    claim["token"], result={"ok": True})
            try:
                self.wait_for_lock_wait("UPDATE jobs SET result_ref")
            finally:
                release.set()
            renewed = renewing.result(timeout=10)
            finishing.result(timeout=10)
        job = self.store.get(self.scope, self.project, "renew-first")
        self.assertEqual((job["status"], job["version"], job["lease_until"]),
                         ("done", renewed["version"] + 1, renewed["lease_until"]))
        self.assert_refused("renew-first", lambda: self.store.renew(
            self.scope, self.project, "renew-first", claim["token"]))
        self.audit()

    def test_planning_attempt_callers_tolerate_the_retained_position(self):
        claim = self.claimed("planning")
        attempt = PlanningAttempt(self.database, self.blobs, self.scope, self.project, "planning", claim["token"])
        renewed = attempt.renew(lease_seconds=120)
        self.assertEqual(self.fact_at(renewed["source_position"]), ("job:planning", "job.started"))
        event = attempt.graph().put_node("Event", {"kind": "after-renewal"}, {"creator": "fixture"})
        self.assertEqual(self.graph.require(event.id).payload["kind"], "after-renewal")
        self.lapse("planning")
        with self.assertRaisesRegex(StorageError, "job_lease_lost"):
            attempt.renew()
        with self.assertRaisesRegex(StorageError, "job_lease_lost"):
            attempt.graph().put_node("Event", {"kind": "late"}, {"creator": "fixture"})


class RenewalReadersTest(_RenewalCase):
    def test_history_and_audit_read_legacy_and_journal_free_renewals(self):
        legacy = self.claimed("legacy")
        positions = [legacy_renew(self.database, self.scope, self.project, "legacy", legacy["token"]) for _ in range(2)]
        modern = self.claimed("modern")
        for _ in range(3):
            self.store.renew(self.scope, self.project, "modern", modern["token"])
        mixed = self.store.renew(self.scope, self.project, "legacy", legacy["token"])
        self.assertEqual(mixed["source_position"], positions[-1])
        self.assertEqual(self.fact_at(mixed["source_position"]), ("job:legacy", "job.renewed"))
        for job_id in ("legacy", "modern"):
            view = JobViews(self.graph, self.blobs).read(job_id)
            self.assertEqual((view["version"], view["attempt"], view["status"]),
                             (self.lease(job_id)[0], 1, "running"))
        with self.admin.transaction():
            facts = list(journal.envelopes(self.admin, self.scope.workspace, "job.renewed"))
            self.assertEqual([fact["position"] for fact in facts], positions)
            self.assertEqual([fact["payload"]["job"]["version"] for fact in facts], [2, 3])
        report = self.audit()
        self.assertEqual((report["mismatched_jobs"], report["lease_renewed_jobs"]), ([], 2))
        # After reconnect, current state and readers are the same.
        database = Database(self.runtime_dsn)
        self.addCleanup(database.close)
        reconnected = JobStore(database, self.blobs)
        for job_id, claim in (("legacy", legacy), ("modern", modern)):
            with self.subTest(job_id=job_id):
                latest = reconnected.renew(self.scope, self.project, job_id, claim["token"])
                job = reconnected.get(self.scope, self.project, job_id)
                self.assertEqual((job["version"], job["lease_until"], job["status"]),
                                 (latest["version"], latest["lease_until"], "running"))
                reconnected.finish(self.scope, self.project, job_id, claim["token"], result={"job": job_id})
                facts = self.facts(job_id)
                self.assertEqual(facts[-1][:2], (latest["version"] + 1, "job.finished"))
                self.assertEqual([version for version, _, _ in facts], sorted({version for version, _, _ in facts}))
                self.assertTrue({kind for _, kind, _ in facts[:-1]} <= LIFECYCLE_KINDS)
                payload = self.finished_payload(job_id)
                self.assertEqual((payload["job"]["status"], payload["job"]["version"], payload["attempt_row"]["status"]),
                                 ("done", latest["version"] + 1, "done"))
                self.assertEqual(payload["job"]["claim_token"], str(claim["token"]))
        self.assertEqual([kind for _, kind, _ in self.facts("legacy")],
                         ["job.accepted", "job.started", "job.renewed", "job.renewed", "job.finished"])
        self.assertEqual([kind for _, kind, _ in self.facts("modern")],
                         ["job.accepted", "job.started", "job.finished"])
        self.assertEqual(self.audit()["lease_renewed_jobs"], 0)

    def finished_payload(self, job_id):
        import json
        raw = self.admin.execute("SELECT body FROM agentos.journal WHERE workspace_id=%s AND stream=%s "
                                 "AND kind='job.finished'", (self.scope.workspace, f"job:{job_id}")).fetchone()[0]
        return json.loads(bytes(raw))["payload"]

    def test_the_audit_still_reports_drift_and_gaps_no_renewal_explains(self):
        claim = self.claimed("drifted")
        self.store.renew(self.scope, self.project, "drifted", claim["token"])
        self.store.accept(self.scope, self.project, job_id="queued", kind="fixture", request={"n": 3})
        self.admin.execute("UPDATE agentos.jobs SET version=version+1 WHERE workspace_id=%s AND id='queued'",
                           (self.scope.workspace,))
        self.admin.execute("UPDATE agentos.jobs SET claim_token=gen_random_uuid() WHERE workspace_id=%s "
                           "AND id='drifted'", (self.scope.workspace,))
        with self.admin.transaction():
            report = comparison(self.admin, self.scope.workspace)
        self.assertFalse(report["equal"])
        self.assertEqual(report["mismatched_jobs"], ["drifted", "queued"])

    def test_only_a_running_attempt_explains_a_version_gap(self):
        running = {"schema": "agentos.job-history.v1", "attempt": 1, "job": {"claim_token": "a"},
                   "attempt_row": {"status": "running"}}
        later = {"schema": "agentos.job-history.v1", "attempt": 1, "job": {"claim_token": "a"}}
        self.assertTrue(renewed_since(running, later))
        self.assertTrue(renewed_since(running, {**later, "job": {"claim_token": None}}))
        self.assertFalse(renewed_since(running, {**later, "job": {"claim_token": "b"}}))
        self.assertFalse(renewed_since(running, {**later, "attempt": 2}))
        self.assertFalse(renewed_since({**running, "attempt_row": {"status": "queued"}}, later))
        self.assertFalse(renewed_since({**running, "job": {"claim_token": None}}, later))
        self.assertFalse(renewed_since({**running, "schema": "legacy"}, later))

    def guarded(self, job_id, renew):
        """A planning claim recorded with its dispatch guard, renewed by ``renew``, then expired."""
        self.store.accept(self.scope, self.project, job_id=job_id, kind="new_idea", request={"idea_text": job_id})
        with self.database.transaction(self.scope) as conn:
            claim = guard_dispatch(conn, self.scope, self.project, job_id, self.store.claim_locked(
                conn, self.scope, self.project, job_id=job_id, expected_version=0))
        for _ in range(3):
            renew(job_id, claim["token"])
        self.lapse(job_id)
        self.assertEqual(self.store.expire(self.scope, self.project), 1)
        return claim

    def proof(self, job_id):
        from agentos.storage.planning_reconciliation import KINDS, RECOVERY_PREFIX, SETTLED_REASON, \
            SETTLED_WITHOUT_PROPOSAL, _HISTORY_LIMIT
        with self.database.read_snapshot(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            rows = conn.execute(RECOVERY_QUERY, (self.scope.workspace, self.project, sorted(KINDS),
                RECOVERY_PREFIX + "%", SETTLED_WITHOUT_PROPOSAL, SETTLED_REASON.format("%"),
                self.scope.principal, _HISTORY_LIMIT)).fetchall()
            row = next((row for row in rows if row["id"] == job_id), None)
            return row, row and restart_fenced(conn, self.graph, row, self.scope.principal)

    def test_restart_recovery_proves_fencing_across_both_renewal_histories(self):
        renewers = {
            "legacy-fenced": lambda job_id, token: legacy_renew(self.database, self.scope, self.project, job_id, token),
            "journal-free-fenced": lambda job_id, token: self.store.renew(self.scope, self.project, job_id, token)}
        for job_id, renew in renewers.items():
            with self.subTest(job_id=job_id):
                self.guarded(job_id, renew)
                row, proof = self.proof(job_id)
                self.assertEqual(proof, {"boundary": "planning_worker.handler", "claimed_version": 1,
                                         "fenced_version": row["version"], "lease_renewals": 3})
                self.assertEqual(row["version"], 6)
        self.assertEqual(len(self.facts("legacy-fenced")), 7)
        self.assertEqual([kind for _, kind, _ in self.facts("journal-free-fenced")],
                         ["job.accepted", "job.started", "job.dispatch_guarded", "job.expired"])
        self.audit()

    def test_a_dispatched_or_unguarded_attempt_keeps_manual_recovery(self):
        def dispatched(job_id, token):
            self.store.renew(self.scope, self.project, job_id, token)
            with self.database.transaction(self.scope) as conn:
                require_project(conn, self.scope, self.project, write=True)
                conn.execute("UPDATE jobs SET version=version+1 WHERE workspace_id=%s AND id=%s",
                             (self.scope.workspace, job_id))
                record(conn, self.scope, self.project, job_id, DISPATCHED,
                       {"boundary": "planning_worker.handler", "attempt": 1})
        self.guarded("dispatched", dispatched)
        row, proof = self.proof("dispatched")
        self.assertIsNotNone(row)
        self.assertIsNone(proof)
        self.store.accept(self.scope, self.project, job_id="unguarded", kind="new_idea", request={"idea_text": "u"})
        claim = self.store.claim(self.scope, self.project, "unguarded", expected_version=0)
        self.store.renew(self.scope, self.project, "unguarded", claim["token"])
        self.lapse("unguarded")
        self.store.expire(self.scope, self.project)
        with self.database.read_snapshot(self.scope) as conn:
            row = conn.execute("SELECT * FROM job_current WHERE workspace_id=%s AND id='unguarded'",
                               (self.scope.workspace,)).fetchone()
            self.assertIsNone(restart_fenced(conn, self.graph, row, self.scope.principal))
        self.audit()


class RestartRecoveryAfterRenewalsTest(NativeGraphCase):
    """The established startup recovery settles and retries a guarded attempt
    renewed by either path, through the real Jobs reconciliation pass."""

    _source = planning_jobs.PlanningRestartRecoveryTest
    setUp, tearDown = _source.setUp, _source.tearDown
    _digest_fixture_repo, _service, _job_store = _source._digest_fixture_repo, _source._service, _source._job_store
    _launched, _fence, _reconcile = _source._launched, _source._fence, _source._reconcile
    _assert_recovered, _idea = _source._assert_recovered, _source._idea

    def test_a_renewed_attempt_fenced_before_dispatch_is_recovered_once(self):
        store = self.jobs.store
        modern, modern_claim = self._launched()
        legacy, legacy_claim = self._launched(idea_id=self._idea("legacy docs"))
        for _ in range(2):
            store.renew(self.scope, self.project, modern, modern_claim["token"])
            legacy_renew(self.database, self.scope, self.project, legacy, legacy_claim["token"])
        for job_id in (modern, legacy):
            self._fence(job_id)
        launch = self._reconcile()
        for job_id in (modern, legacy):
            with self.subTest(job_id=job_id):
                job = self._assert_recovered(job_id)
                evidence = job["attempts"][1]["error"]["detail"]["automatic_recovery"]
                self.assertEqual((evidence["lease_renewals"], evidence["claimed_version"]), (2, 1))
        self.assertEqual(sorted(call.args[0] for call in launch.call_args_list), sorted((modern, legacy)))


if __name__ == "__main__":
    unittest.main()
