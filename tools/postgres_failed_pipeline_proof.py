"""Failed-candidate claims, races and owner deferral on disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.service import MissionService
from agentos.errors import ServiceError
from agentos.runner.worktrees import WorktreeAllocation
from agentos.storage import failed_pipeline, pipeline_choices, recovery, startup_reconcile
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.pipeline_restart import prior_claims
from agentos.workflow import ObservedEvent
from tools.postgres_approval_checks import exercise_approval
from tools.postgres_candidate_checks import _exercise_candidate
from tools.postgres_core_proof import rejected
from tools.postgres_failed_recovery_proof import window
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, proof_cli
from tools.postgres_run_retry_proof import failed
from tools.postgres_startup_checks import IDENTITY


def candidate(service, payload, label):
    row, paths, retained = failed(service, payload, label)
    paths.outcome.write_text(json.dumps({"status": "succeeded", "provider_group_dead": True}))
    with (retained.parent / "app.py").open("a") as out:
        out.write("\n# Retained candidate awaiting verification.\n")
    assert service._recovery_eligibility(label, row=row).retry_pipeline == "eligible"
    return row


def checks(service, payload):
    graph = service.graph
    unchanged = candidate(service, payload, 'failed-check-unchanged')
    run = graph.require(unchanged['run_id'])
    allocation = WorktreeAllocation.from_dict(dict(run.payload['allocation']))
    manager = service._worktree_manager(allocation.repository_root)
    head = manager.commit_all(allocation, message='Record failed verification candidate')
    evidence = graph.put_node('Evidence', {'passed': False, 'head_commit': head,
        'observations': [{'argv': ['python3', '-m', 'unittest'], 'exit_code': 1,
                          'stderr_tail': 'AssertionError: required behavior missing'}]}, {'creator': 'fixture'})
    graph.put_edge(run.id, evidence.id, 'produced')
    before = graph.mutation_token()
    rejected(ServiceError, lambda: service.retry_pipeline(unchanged['mission_id']))
    assert graph.mutation_token() == before
    assert service._mission_row(unchanged['mission_id'])['state'] == 'FAILED'
    with (Path(allocation.worktree_path) / 'app.py').open('a') as output:
        output.write('\n# Candidate repaired before requesting new proof.\n')
    manager.commit_all(allocation, message='Repair retained verification candidate')
    assert service._recovery_eligibility(unchanged['mission_id']).retry_pipeline == 'eligible'
    row = candidate(service, payload, "failed-pipeline-owner")
    before = graph.mutation_token()
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=False):
        rejected(StorageError, lambda: service.retry_pipeline(row["mission_id"]))
    assert graph.mutation_token() == before
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), \
            patch("agentos.storage.workflow.append", side_effect=RuntimeError("fixture reentry failure")):
        rejected(RuntimeError, lambda: service.retry_pipeline(row["mission_id"]))
    assert graph.mutation_token() == before
    stages = []
    def verify(bound, mission_id, _run, *_args, **_kwargs):
        stages.append(mission_id)
        bound._observe(mission_id, "FAILED", trigger="verification_failed", cursor=bound._cursor(mission_id),
                       run_id=_run.id, blocked="fixture verification refusal")
    def retry():
        try:
            return service.retry_pipeline(row["mission_id"])
        except StorageError:
            return None
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), \
            patch.object(MissionService, "_verify_and_review", new=verify):
        # Both callers must enter with the same failed-state observation. A
        # later intentional retry of a settled failure is a separate effort.
        observation = failed_pipeline.claim
        from threading import Barrier
        barrier = Barrier(2)
        def together(bound, observed, facts, **kwargs):
            barrier.wait(timeout=5)
            return observation(bound, observed, facts, **kwargs)
        with patch.object(failed_pipeline, "claim", new=together), ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: retry(), range(2)))
    assert stages == [row["mission_id"]]
    with graph.transaction() as tx:
        assert len(prior_claims(tx, row["run_id"])) == 1
    active = candidate(service, payload, "active-pipeline-explicit")
    service._command(active["mission_id"], "VERIFYING", trigger="retry_pipeline", cursor=service._cursor(active["mission_id"]),
                     run_id=active["run_id"])
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), \
            patch.object(MissionService, "_verify_and_review", new=verify):
        assert service.retry_pipeline(active["mission_id"])["state"] == "FAILED"
    assert stages.count(active["mission_id"]) == 1
    with graph.transaction() as tx:
        assert len(prior_claims(tx, active["run_id"])) == 1
    unknown = candidate(service, payload, "failed-pipeline-unknown")
    window(service)
    service.previous_worker_heartbeat["verifying_reviewing"] = [unknown["mission_id"]]
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), \
            patch.object(MissionService, "_verify_and_review", side_effect=RuntimeError("fixture interrupted stage")) as stage:
        rejected(RuntimeError, service.recover_restart_failures)
        assert service._mission_row(unknown["mission_id"])["state"] == "VERIFYING"
        findings = service.reconcile()
        assert any(item.get("reason") == "storage.pipeline_restart_outcome_unknown" for item in findings), findings
        rejected(StorageError, lambda: service.retry_pipeline(unknown["mission_id"]))
        assert stage.call_count == 1
    changed = candidate(service, payload, "failed-pipeline-changed")
    with patch.object(MissionService, "_pipeline_candidate_matches", side_effect=[True, False]), \
            patch.object(MissionService, "_verify_and_review", side_effect=AssertionError("changed candidate stage")):
        rejected(StorageError, lambda: service.retry_pipeline(changed["mission_id"]))
    assert not graph.produced_events(changed["run_id"], kind="recovery.pipeline_resumed")
    deferred = candidate(service, payload, "failed-pipeline-deferred")
    original = failed_pipeline.claim
    def defer(bound, observed, facts, **kwargs):
        receipt, result = original(bound, observed, facts, **kwargs)
        current = service._mission_row(observed["mission_id"])
        card, _ = pipeline_choices.offer(graph, current, expected_epoch=service.registry.epoch, observed_at="fixture")
        service.answer_decision(decision_id=card.id, choice="defer", approver="fixture-owner", channel="browser")
        return receipt, result
    with patch.object(failed_pipeline, "claim", new=defer), \
            patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), \
            patch.object(MissionService, "_verify_and_review", side_effect=AssertionError("owner deferred stage")):
        rejected(StorageError, lambda: service.retry_pipeline(deferred["mission_id"]))
    assert not graph.produced_events(deferred["run_id"], kind="recovery.pipeline_resumed")
    # A pipeline this worker started is never treated as interrupted: neither
    # while its hand-off waits for the Driver nor while its advance runs.
    from agentos.storage.pipeline_restart import advancing
    fresh = candidate(service, payload, "failed-pipeline-live-here")
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True):
        assert failed_pipeline.route(service, fresh["mission_id"])["state"] == "VERIFYING"
    waiting = service._mission_row(fresh["mission_id"])
    assert failed_pipeline.pending_handoff(service, fresh["mission_id"]) is not None
    def scanned():
        return [item for item in service.reconcile() if item.get("mission") == fresh["mission_id"]]
    assert scanned() == [] and service._mission_row(fresh["mission_id"]) == waiting
    handoff = failed_pipeline.pending_handoff(service, fresh["mission_id"])
    with advancing(fresh["run_id"]):
        assert failed_pipeline.take_handoff(service, handoff) is not None
        assert scanned() == [] and service._mission_row(fresh["mission_id"]) == waiting
    # Once that advance is gone with no result, the scan reports it as before.
    assert [item.get("reason") or item.get("action") for item in scanned()], "a dead taken hand-off was skipped"
    # An earlier check with an unknown outcome refuses before the claim: the
    # Build keeps its state and nothing is written, on both retry entries.
    unsettled = candidate(service, payload, "failed-pipeline-unknown-check")
    from agentos.storage.pipeline_choice_service import _event_write
    with graph.transaction() as tx:
        _event_write(unsettled["run_id"], "verification.operation.intent", {"operation_id": "fixture-unknown",
            "binding": None, "data": {}, "command_id": None, "command_key": None})(tx)
    before = graph.mutation_token()
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), \
            patch.object(MissionService, "_verify_and_review", side_effect=AssertionError("unknown check stage")):
        for entry in (service.retry_pipeline, lambda mission: failed_pipeline.route(service, mission)):
            try:
                entry(unsettled["mission_id"])
            except ServiceError as exc:
                assert exc.code == "verification.operation_previous_unknown", exc
            else:
                raise AssertionError("an unknown earlier check was resumed")
    assert graph.mutation_token() == before
    assert service._mission_row(unsettled["mission_id"])["state"] == unsettled["state"]
    recovery.fence_project(graph.database, graph.scope, graph.project, reason="fixture stale recovery")
    with patch.object(startup_reconcile, "load_recorded_identity", side_effect=AssertionError("fenced file read")):
        rejected(StorageError, lambda: service.retry_pipeline(row["mission_id"]))


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix="aos-failed-pipeline-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, _ = scoped_identity(admin, "failed pipeline")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture host")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, reading):
                payload = exercise_approval(service, reading, root, admin=admin)
                _exercise_candidate(service, root, payload, off_track=False, restart="failed")
                with patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY):
                    checks(service, payload)
            return {"atomic_failed_pipeline_reentry": True, "single_claim_and_unknown_attempt_hold": True,
                "actual_failed_candidate_reaches_local_delivery": True,
                "unchanged_failed_check_refuses_before_claim_and_repaired_candidate_can_resume": True,
                "changed_candidate_and_owner_defer_stop_stages": True, "providers_invoked": False, "production_connected": False}
        finally:
            database.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
