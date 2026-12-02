#!/usr/bin/env python3
"""Qualify planning metadata, historical evidence and stale-worker denial locally."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage import job_history, recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.job_details import JobDetails
from agentos.storage.job_recoveries import JobRecoveries
from agentos.storage.jobs import JobStore
from agentos.storage.schema import install
from tools.postgres_rehearsal import disposable_postgres
from tools.postgres_core_proof import rejected


def heartbeat_contention(admin, database, blobs, scope, project, root):
    import psycopg
    import time
    from agentos.storage.planning_attempt import PlanningAttempt
    from agentos.storage.planning_worker import _WorkerLease
    jobs = JobStore(database, blobs)
    jobs.accept(scope, project, job_id='heartbeat-contention', kind='planning', request={})
    claim = jobs.claim(scope, project, 'heartbeat-contention', expected_version=0)
    attempt = PlanningAttempt(database, blobs, scope, project, 'heartbeat-contention', claim['token'])
    lease = _WorkerLease(attempt, root / 'absent-stream', 300)
    with admin.transaction():
        admin.execute('SELECT position FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE', (scope.workspace,))
        lease._pulse()  # Real PostgreSQL lock timeout; the live lease survives.
        lease.check()
    before = jobs.get(scope, project, 'heartbeat-contention')['version']
    lease._pulse()
    assert jobs.get(scope, project, 'heartbeat-contention')['version'] > before
    with patch.object(lease, 'renewed_at', time.monotonic() - 301), patch.object(attempt, 'renew', side_effect=psycopg.errors.LockNotAvailable()):
        rejected(psycopg.errors.LockNotAvailable, lease._pulse)
    expiry = admin.execute("SELECT lease_until FROM agentos.jobs WHERE workspace_id=%s AND id='heartbeat-contention'",
                           (scope.workspace,)).fetchone()[0]
    try:
        admin.execute("UPDATE agentos.jobs SET lease_until=clock_timestamp()-interval '1 second' "
                      "WHERE workspace_id=%s AND id='heartbeat-contention'", (scope.workspace,))
        rejected(StorageError, lease._pulse)
    finally:
        admin.execute("UPDATE agentos.jobs SET lease_until=%s WHERE workspace_id=%s AND id='heartbeat-contention'",
                      (expiry, scope.workspace))
    jobs.finish(scope, project, 'heartbeat-contention', claim['token'], result={'completed': True})
    assert jobs.get(scope, project, 'heartbeat-contention')['status'] == 'done'


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-job-proof-") as directory, disposable_postgres(binaries) as dsn:
        blobs = BlobStore(Path(directory))
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute("CREATE ROLE aos_runtime LOGIN NOSUPERUSER NOBYPASSRLS")
            install(admin, runtime_role="aos_runtime")
            identity = IdentityAdmin(admin)
            workspace = identity.workspace("planning metadata")
            person = identity.person(workspace, "fixture")
            principal = identity.principal(workspace, person, provider="fixture", subject="writer")
            project = identity.project(workspace, "visible")
            other_project = identity.project(workspace, "invisible")
            identity.membership(workspace, project, principal, "owner")
            runtime = Database(make_conninfo(dsn, user="aos_runtime"))
            try:
                scope = Scope(workspace, principal)
                jobs, details = JobStore(runtime, blobs), JobDetails(runtime, blobs)
                recoveries = JobRecoveries(runtime, blobs)
                with patch("agentos.storage.jobs.record", side_effect=RuntimeError("journal crash")):
                    rejected(RuntimeError, lambda: jobs.accept(scope, project, job_id="rollback", kind="planning", request={}))
                assert jobs.get(scope, project, "rollback") is None
                jobs.accept(scope, project, job_id="plan", kind="planning", request={"idea_id": "idea-1"}, meta={"engine": "fixture"})
                accepted = jobs.get(scope, project, "plan")
                assert accepted["association_id"] == "idea-1" and accepted["accepted_at"] is not None
                worker = jobs.claim(scope, project, "plan", expected_version=0, reasoning_effort="high")
                def reserve(key, token=worker["token"], trigger=None):
                    return recoveries.reserve(scope, project, "plan", token, retry_class="base_freshness",
                                              trigger=trigger or {"base": "a" * 40}, key=key, limit=2)
                rejected(StorageError, lambda: reserve("stale", token=uuid4()))
                with patch("agentos.storage.job_recoveries.record", side_effect=RuntimeError("history crash")):
                    rejected(RuntimeError, lambda: reserve("first"))
                assert recoveries.page(scope, project, "plan")["items"] == []
                assert reserve("first") and not reserve("first")
                rejected(StorageError, lambda: reserve("first", trigger={"base": "b" * 40}))
                with ThreadPoolExecutor(max_workers=2) as pool:
                    assert sorted(pool.map(reserve, ("second", "third"))) == [False, True]
                assert not reserve("exhausted")
                first_page = recoveries.page(scope, project, "plan", limit=1)
                second_page = recoveries.page(scope, project, "plan", after=first_page["next_after"], limit=1)
                assert len(first_page["items"]) == len(second_page["items"]) == 1 and second_page["next_after"] is None
                assert first_page["items"][0]["id"] != second_page["items"][0]["id"]
                rejected(psycopg.errors.InsufficientPrivilege, lambda: recoveries.reserve(
                    scope, other_project, "plan", worker["token"], retry_class="base_freshness", trigger={}, key="forged"))
                rejected(StorageError, lambda: details.stream(scope, project, "plan", uuid4(), b"forged", key="forged"))
                rejected(psycopg.errors.InsufficientPrivilege,
                         lambda: details.stream(scope, other_project, "plan", worker["token"], b"forbidden", key="cross"))
                original_stream = b"partial transcript\n"
                response = details.stream(scope, project, "plan", worker["token"], original_stream, key="stream-1")
                assert response == details.stream(scope, project, "plan", worker["token"], original_stream, key="stream-1")
                first_ref = jobs.get(scope, project, "plan")["attempts"][0]["stream_ref"]
                details.stream(scope, project, "plan", worker["token"], b"complete transcript\n", key="stream-2")
                details.refreshed(scope, project, "plan", worker["token"], from_commit="a"*40, to_commit="b"*40, key="refresh")
                jobs.finish(scope, project, "plan", worker["token"], error_code="provider_unavailable", error_detail={"cause": "fixture"})
                failed = jobs.get(scope, project, "plan")
                assert failed["accepted_at"] == accepted["accepted_at"] and failed["refresh_to_commit"] == "b"*40
                assert blobs.read_json(failed["attempts"][0]["error_ref"]) == {"cause": "fixture"}
                assert failed["attempts"][0]["reasoning_effort"] == "high"
                rejected(StorageError, lambda: details.dismiss(scope, project, "plan", expected_version=failed["version"], key="ineligible"))
                jobs.retry(scope, project, "plan", expected_version=failed["version"], reason="operator retry", retry_kind="manual", reasoning_effort="xhigh")
                queued = jobs.get(scope, project, "plan")
                second = jobs.claim(scope, project, "plan", expected_version=queued["version"])
                assert not reserve("new-attempt", token=second["token"])
                attempt_page = jobs.get(scope, project, "plan", attempt_limit=1)
                assert attempt_page["next_attempt"] == 1
                assert jobs.get(scope, project, "plan", after_attempt=1, attempt_limit=1)["next_attempt"] is None
                rejected(ValueError, lambda: jobs.get(scope, project, "plan", attempt_limit=0))
                rejected(StorageError, lambda: reserve("old-worker"))
                rejected(StorageError, lambda: details.refreshed(scope, project, "plan", worker["token"], from_commit="b"*40, to_commit="c"*40, key="stale"))
                jobs.finish(scope, project, "plan", second["token"], result={"mission_id": "proposal"}, stream=b"attempt two\n")
                done = jobs.get(scope, project, "plan")
                assert done["attempts"][1]["reasoning_effort"] == "xhigh"
                assert done["attempts"][1]["retry_kind"] == "manual"
                assert blobs.read_json(done["attempts"][1]["result_ref"]) == {"mission_id": "proposal"}
                def orphan_pointer():
                    with admin.transaction():
                        admin.execute("UPDATE agentos.jobs SET current_attempt=999 WHERE id='plan'")
                rejected(psycopg.errors.ForeignKeyViolation, orphan_pointer)
                with admin.transaction():
                    rejected(psycopg.errors.ForeignKeyViolation, lambda: admin.execute(
                        "INSERT INTO agentos.job_attempts(workspace_id,project_id,job_id,attempt,status) VALUES(%s,%s,'plan',3,'queued')",
                        (workspace, other_project)))
                assert jobs.get(scope, project, "plan")["current_attempt"] == 2
                heartbeat_contention(admin, runtime, blobs, scope, project, Path(directory))
                assert recovery.verify(admin, workspace, blobs)["healthy"]
                with runtime.transaction(scope) as conn:
                    rejected(psycopg.errors.InsufficientPrivilege, lambda: conn.execute("DELETE FROM job_recoveries"))
                with admin.transaction():
                    admin.execute("DELETE FROM agentos.job_recoveries WHERE id=%s", (first_page["items"][0]["id"],))
                    assert not job_history.comparison(admin, workspace)["equal"]
                    raise psycopg.Rollback()
                # A replaced stream is still referenced by immutable history.
                path = blobs.path(first_ref["sha256"])
                saved = path.with_suffix(".retained")
                path.rename(saved)
                try:
                    rejected(StorageError, lambda: recovery.verify(admin, workspace, blobs))
                finally:
                    saved.rename(path)
                with admin.transaction():
                    admin.execute("UPDATE agentos.job_attempts SET reasoning_effort='silently changed' WHERE job_id='plan' AND attempt=1")
                    assert not job_history.comparison(admin, workspace)["equal"]
                    raise psycopg.Rollback()
                jobs.accept(scope, project, job_id="invalid", kind="planning", request={})
                invalid = jobs.claim(scope, project, "invalid", expected_version=0)
                jobs.finish(scope, project, "invalid", invalid["token"], error_code="queued_idea.not_found")
                dismissed = details.dismiss(scope, project, "invalid", expected_version=2, key="dismiss")
                assert details.dismiss(scope, project, "invalid", expected_version=2, key="dismiss") == dismissed
                assert jobs.get(scope, project, "invalid")["dismissed_at"] is not None
                assert recovery.verify(admin, workspace, blobs)["healthy"]
            finally:
                runtime.close()
        return {"schema": "agentos.planning-storage-proof.v1", "atomic_job_history": True,
                "brief_heartbeat_contention_retries_but_expiry_and_prolonged_failure_refuse": True,
                "metadata_and_attempt_evidence_preserved": True, "replaced_artifact_still_required": True,
                "stale_and_cross_project_workers_denied": True, "dismissal_policy_retained": True,
                "cold_comparison_detects_drift": True, "single_selected_attempt_authority": True,
                "orphan_and_wrong_project_attempts_denied": True,
                "recovery_limits_survive_new_attempts": True, "duplicate_recovery_never_reauthorizes": True,
                "attempt_and_recovery_reads_bounded": True, "production_connected": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
