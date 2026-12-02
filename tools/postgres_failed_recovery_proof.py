"""Automatic native restart recovery from disposable transition evidence."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.errors import ServiceError
from agentos.service import MissionService, RecoveryEligibility
from agentos.storage import recovery, startup_reconcile
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.mission_blockers import set_blocked
from agentos.storage.pipeline_restart import prior_claims
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_approval_checks import exercise_approval
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, proof_cli
from tools.postgres_run_retry_proof import failed
from tools.postgres_startup_checks import IDENTITY


def window(service):
    service.worker_started_at = time.time()
    service.previous_worker_heartbeat = {"at": service.worker_started_at - 60,
                                       "worker_started_at": service.worker_started_at - 120}


def checks(service, reading, payload):
    import psycopg
    graph = service.graph
    with patch("agentos.storage.workflow.utc_now", return_value="2000-01-01T00:00:00.000Z"):
        old, _, retained = failed(service, payload, "automatic-old-failure")
    set_blocked(graph, old["mission_id"], "run.provider_failed: refreshed advisory", expected_version=old["workflow_version"])
    recent, _, _ = failed(service, payload, "automatic-recent-failure")
    window(service)
    rejected(psycopg.errors.InsufficientPrivilege, reading.recover_restart_failures)
    with patch.object(service, "startup_canaries_ready", False):
        rejected(ServiceError, service.recover_restart_failures)
    # A bounded first page visits the old failure without reading its process
    # files, then retains the recent failure for the next recovery pass.
    with patch("agentos.storage.sweep_pages.PAGE_SIZE", 1), \
            patch.object(startup_reconcile, "load_recorded_identity", side_effect=AssertionError("uncorrelated file access")):
        assert service.recover_restart_failures() == []
    checkpoints = graph.nodes_of_type("Receipt")
    assert any(node.payload.get("effect") == "maintenance_sweep_page"
               and node.payload.get("remaining") is True
               and node.payload.get("after") == old["mission_id"] for node in checkpoints)
    set_blocked(graph, recent["mission_id"], "auto-fix exhausted", expected_version=recent["workflow_version"])
    pipeline_only = RecoveryEligibility("retry_pipeline", "fixture surviving candidate", retry_pipeline="eligible")
    with patch.object(MissionService, "_recovery_eligibility", return_value=pipeline_only), \
            patch.object(MissionService, "start_run", side_effect=AssertionError("automatic fresh lineage")):
        findings = service.recover_restart_failures()
        assert findings == [{"mission": recent["mission_id"], "run": recent["run_id"],
                             "action": "reconciliation_required", "reason": "storage.pipeline_restart_candidate_changed"}]
    set_blocked(graph, recent["mission_id"], "run.provider_failed", expected_version=recent["workflow_version"])
    with patch("agentos.storage.workflow.append", side_effect=RuntimeError("fixture atomic retry failure")):
        before = graph.mutation_token()
        rejected(RuntimeError, service.recover_restart_failures)
        assert graph.mutation_token() == before
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = [item for rows in pool.map(lambda _: service.recover_restart_failures(), range(3)) for item in rows]
    assert sum(item["action"] == "retry_run" for item in results) == 1, results
    assert graph.mission_rows(mission_id=old["mission_id"])[0]["state"] == "FAILED" and retained.is_file()
    assert graph.mission_rows(mission_id=recent["mission_id"])[0]["state"] == "APPROVED"
    with graph.transaction() as tx:
        assert prior_claims(tx, old["run_id"]) == []
        claims = prior_claims(tx, recent["run_id"])
        assert len(claims) == 1
        assert claims[0].payload["automatic"] and claims[0].payload["budget_free"]
        assert claims[0].payload["correlated"] and claims[0].payload["failure_at"] <= service.worker_started_at
    assert service.recover_restart_failures() == []
    bad, _, _ = failed(service, payload, "automatic-bad-approval", digest="invalid")
    unknown, _, _ = failed(service, payload, "automatic-unknown")
    window(service)
    with patch.object(MissionService, "start_run", side_effect=RuntimeError("fixture callback interruption")) as start:
        rejected(RuntimeError, service.recover_restart_failures)
        service._observe(unknown["mission_id"], "RECOVERY_REQUIRED", trigger="launch_failed",
                         cursor=service._cursor(unknown["mission_id"]), blocked="launch failed: fixture")
        findings = service.recover_restart_failures()
        assert start.call_count == 1
    reasons = {item["mission"]: item["reason"] for item in findings}
    assert reasons[unknown["mission_id"]] == "storage.pipeline_restart_outcome_unknown", reasons
    assert reasons[bad["mission_id"]] == "approval.digest_mismatch", reasons
    window(service)
    assert all(item["action"] != "retry_run" for item in service.recover_restart_failures())
    recovery.fence_project(graph.database, graph.scope, graph.project, reason="fixture restart fence")
    with patch.object(startup_reconcile, "load_recorded_identity", side_effect=AssertionError("fenced file read")):
        rejected(StorageError, service.recover_restart_failures)


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix="aos-failed-recovery-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, _ = scoped_identity(admin, "automatic failed recovery")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture host")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, reading):
                payload = exercise_approval(service, reading, root, admin=admin)
                with patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY):
                    checks(service, reading, payload)
            return {"bounded_public_restart_collection": True, "old_failure_not_freshened_by_advisory": True,
                "atomic_correlated_claim_and_single_winner": True, "unknown_attempt_retained_across_restarts": True,
                "reader_canary_and_epoch_fences": True, "providers_invoked": False, "production_connected": False}
        finally:
            database.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
