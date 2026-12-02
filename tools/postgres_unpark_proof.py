"""Disposable owner unpark choices, atomic retry adoption and restore refusal."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.errors import ServiceError
from agentos.runner.process import ProcessHandle
from agentos.service import MissionService
from agentos.storage import recovery, run_retry, startup_reconcile, unpark
from agentos.storage.database import Database, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.identity import IdentityAdmin
from agentos.storage.mission_blockers import set_blocked
from agentos.storage.pipeline_restart import prior_claims
from tools.postgres_approval_checks import exercise_approval
from tools.postgres_candidate_checks import _exercise_candidate
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, proof_cli
from tools.postgres_run_retry_proof import failed
from tools.postgres_startup_checks import IDENTITY

PARK = "parked after fix exhaustion; fixture behavioral blocker"


def parked(service, payload, label):
    row, _, retained = failed(service, payload, label)
    set_blocked(service.graph, label, PARK, expected_version=row["workflow_version"])
    return service._mission_row(label), retained


def answer(service, card, choice):
    return service.answer_decision(decision_id=card, choice=choice, approver="fixture-owner", channel="browser")


def choices(service, reading, alternate, payload):
    import psycopg
    graph = service.graph
    row, retained = parked(service, payload, "unpark-owner")
    with graph.transaction() as tx:
        for _ in range(1001):
            tx.put_node("Decision", {"kind": "recovery_unpark", "mission_id": "unrelated"}, {"creator": "fixture"})
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", side_effect=RuntimeError("fixture offer edge failure")):
        rejected(RuntimeError, lambda: service.retry_run(row["mission_id"]))
    assert graph.mutation_token() == before
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.retry_run(row["mission_id"]))
    with patch.object(run_retry, "observe", side_effect=AssertionError("parked process observation")):
        with ThreadPoolExecutor(max_workers=3) as pool:
            offered = list(pool.map(lambda _: service.retry_run(row["mission_id"]), range(3)))
    assert len({item["decision_id"] for item in offered}) == 1
    assert sum(item["outcome"] == "decision_requested" for item in offered) == 1
    card = offered[0]["decision_id"]
    # The first requested action remains the visible action while a card is open.
    other = service.retry_pipeline(row["mission_id"])
    assert other["decision_id"] == card and other["requested_action"] == "retry_run"
    with patch.object(startup_reconcile, "load_recorded_identity", side_effect=AssertionError("foreign-host process read")):
        rejected(StorageError, lambda: answer(alternate, card, "unpark"))
    assert graph.neighbors(card, edge_type="answers", direction="in") == []
    with patch.object(unpark, "event", side_effect=RuntimeError("fixture answer event failure")):
        rejected(RuntimeError, lambda: answer(service, card, "keep_parked"))
    assert graph.neighbors(card, edge_type="answers", direction="in") == []
    with patch.object(ProcessHandle, "outcome", side_effect=AssertionError("keep-parked process read")), \
            patch.object(service, "startup_canaries_ready", False):
        result = answer(service, card, "keep_parked")
    assert result["blocked_reason"] == PARK and retained.is_file()
    fresh = service.retry_run(row["mission_id"])["decision_id"]
    assert fresh != card
    rejected(ServiceError, lambda: answer(service, card, "unpark"))
    with patch("agentos.storage.workflow.append", side_effect=RuntimeError("fixture retry state failure")):
        before = graph.mutation_token()
        rejected(RuntimeError, lambda: answer(service, fresh, "unpark"))
        assert graph.mutation_token() == before
    assert graph.neighbors(fresh, edge_type="answers", direction="in") == []
    assert service._mission_row(row["mission_id"])["blocked_reason"] == PARK
    def race():
        try:
            return answer(service, fresh, "unpark")
        except (StorageError, ServiceError):
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: race(), range(2)))
    assert sum(item is not None for item in results) == 1
    assert service._mission_row(row["mission_id"])["state"] == "APPROVED" and retained.is_file()
    responses = graph.neighbors(fresh, edge_type="answers", direction="in")
    assert len(responses) == 1 and responses[0][1].payload["choice"] == "unpark"
    with graph.transaction() as tx:
        claims = prior_claims(tx, row["run_id"])
        assert len(claims) == 1 and claims[0].payload["unpark_answer_id"] == responses[0][1].id
    assert len(graph.produced_events(row["mission_id"], kind="recovery.unparked")) == 1
    unknown, _ = parked(service, payload, "unpark-unknown")
    card = service.retry_run(unknown["mission_id"])["decision_id"]
    graph.put_node("Receipt", {"effect": "restart_recovery", "run": unknown["run_id"]}, {"creator": "fixture"})
    rejected(StorageError, lambda: answer(service, card, "unpark"))
    assert graph.neighbors(card, edge_type="answers", direction="in") == []
    assert service._mission_row(unknown["mission_id"])["blocked_reason"] == PARK
    interrupted, _ = parked(service, payload, "unpark-interrupted")
    card = service.retry_run(interrupted["mission_id"])["decision_id"]
    with patch.object(MissionService, "start_run", side_effect=RuntimeError("fixture after unpark claim")) as start:
        rejected(RuntimeError, lambda: answer(service, card, "unpark"))
        rejected(ServiceError, lambda: answer(service, card, "unpark"))
        assert start.call_count == 1
    assert len(graph.neighbors(card, edge_type="answers", direction="in")) == 1
    stale, _ = parked(service, payload, "unpark-stale")
    card = service.retry_run(stale["mission_id"])["decision_id"]
    set_blocked(graph, stale["mission_id"], PARK + " changed", expected_version=stale["workflow_version"])
    rejected(StorageError, lambda: answer(service, card, "unpark"))
    return stale


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix="aos-unpark-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, _ = scoped_identity(admin, "owner unpark")
        catalog = IdentityAdmin(admin)
        host, other = catalog.host(scope.workspace, "first"), catalog.host(scope.workspace, "other")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, reading), \
                    mission_services(database, scope, reader, project, other, root) as (alternate, _):
                payload = exercise_approval(service, reading, root, admin=admin)
                catalog.bind_checkout(scope.workspace, other, payload["repository"]["root"], project)
                with patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY):
                    row = choices(service, reading, alternate, payload)
                _exercise_candidate(service, root, payload, off_track=False, restart="unpark")
                old = service.retry_run(row["mission_id"])["decision_id"]
                recovery.fence_project(database, scope, project, reason="fixture restore")
                with mission_services(database, scope, reader, project, host, root) as (fresh, _), \
                        patch.object(startup_reconcile, "load_recorded_identity", side_effect=AssertionError("restored process read")):
                    rejected(StorageError, lambda: answer(fresh, old, "keep_parked"))
                    card = fresh.retry_run(row["mission_id"])["decision_id"]
                    assert card != old
                    rejected(StorageError, lambda: answer(fresh, card, "unpark"))
                    assert answer(fresh, card, "keep_parked")["blocked_reason"] == PARK + " changed"
                    rejected(StorageError, lambda: service.retry_run(row["mission_id"]))
            return {"scoped_single_offer_and_action_binding": True, "answer_and_retry_rollback_together": True,
                "keep_parked_without_process_observation": True, "unknown_execution_not_unparked": True,
                "stale_cards_and_restored_processes_refused": True, "unparked_candidate_verified_reviewed_delivered_locally": True,
                "providers_invoked": False, "production_connected": False}
        finally:
            database.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
