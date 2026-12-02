"""Disposable native failed-Run recovery races; no model or production effects."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.errors import ServiceError
from agentos.mission import MissionError, mission_digest
from agentos.runner.process import ProcessHandle, RunPaths
from agentos.runner.worktrees import WorktreeManager
from agentos.service import MissionService
from agentos.storage import recovery, run_retry, startup_reconcile
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.mission_blockers import set_blocked
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.pipeline_restart import prior_claims, related
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import ObservedEvent, WorkflowCommand
from tools.postgres_approval_checks import exercise_approval
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture, proof_cli
from tools.postgres_startup_checks import IDENTITY
from tests.test_service_loop import StubEngine, ledgered


def approved(service, payload, label, *, digest=None):
    graph = service.graph
    bound = digest or mission_digest(payload)
    decision = graph.put_node("Decision", {"kind": "approve", "mission_digest": bound}, {"creator": "fixture"})
    answer = graph.put_node("Answer", {"choice": "approve", "digest": bound,
        "base_commit": payload["repository"]["base_commit"]}, {"creator": "fixture"})
    graph.put_edge(answer.id, decision.id, "answers")
    workflow = WorkflowStore(graph.database)
    workflow.create(graph.scope, graph.project, mission_id=label, goal=payload["goal"], key=label,
        mission_payload=payload, decision_id=decision.id)
    workflow.apply(graph.scope, graph.project, WorkflowCommand(mission_id=label, to_state="APPROVED",
        trigger="approve", expected_version=0), key=label + ":approve")
    return label


def failed(service, payload, label, *, digest=None, allocation_patch=None):
    approved(service, payload, label, digest=digest)
    run_id = "run-" + label
    manager = service._worktree_manager(payload["repository"]["root"])
    allocation = manager.allocate(run_id=run_id, base_commit=payload["repository"]["base_commit"],
        branch_name="agentos/" + label)
    retained = Path(allocation.worktree_path) / "retain.txt"
    retained.write_text("Preserve these unfinished notes.\n")
    paths = RunPaths((service.state_root / "runs" / run_id).resolve())
    paths.run_dir.mkdir(parents=True)
    paths.outcome.write_text(json.dumps({"status": "provider_failed", "provider_group_dead": True}))
    stored = {**allocation.to_dict(), **(allocation_patch or {})}
    service._register_local_run(mission_id=label, run_id=run_id, handle=ProcessHandle(run_id, 4242, paths),
        run_payload={"engine": payload["engine"], "supervisor_pid": 4242, "run_dir": str(paths.run_dir),
                     "allocation": stored}, codex_execution={}, cursor=service._cursor(label))
    service._observe(label, "FAILED", trigger="provider_failed", cursor=service._cursor(label),
                     run_id=run_id, blocked="run.provider_failed")
    return service._mission_row(label), paths, retained


def checks(service, reading, alternate, payload):
    import psycopg
    graph = service.graph
    row, paths, retained = failed(service, payload, "retry-owner")
    before = graph.mutation_token()
    with patch.object(startup_reconcile, "load_recorded_identity", side_effect=AssertionError("unauthorized file read")):
        rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.retry_run(row["mission_id"]))
        rejected(StorageError, lambda: alternate.retry_run(row["mission_id"]))
        with patch.object(service, "startup_canaries_ready", False):
            rejected(ServiceError, lambda: service.retry_run(row["mission_id"]))
    assert graph.mutation_token() == before
    for outcome in ({"status": "provider_failed"}, {"status": "provider_failed", "provider_group_dead": False}):
        paths.outcome.write_text(json.dumps(outcome))
        rejected(StorageError, lambda: service.retry_run(row["mission_id"]))
    paths.outcome.write_text(json.dumps({"status": "provider_failed", "provider_group_dead": True}))
    paths.request.write_text("fixture unfinished cleanup")
    rejected(StorageError, lambda: service.retry_run(row["mission_id"]))
    paths.request.unlink()
    assert graph.mutation_token() == before
    with patch("agentos.storage.workflow.append", side_effect=RuntimeError("fixture journal failure")):
        rejected(RuntimeError, lambda: service.retry_run(row["mission_id"]))
    assert graph.mutation_token() == before and retained.is_file()
    original = run_retry.observe
    def changed(service, expected):
        observation = original(service, expected)
        service._observe(expected["mission_id"], "FAILED", trigger="provider_failed", cursor=service._cursor(expected["mission_id"]),
                         run_id=expected["run_id"], blocked="fixture new observation")
        return observation
    with patch.object(run_retry, "observe", new=changed):
        rejected(StorageError, lambda: service.retry_run(row["mission_id"]))
    assert not graph.produced_events(row["run_id"], kind="recovery.rerun")
    with graph.transaction() as tx:
        assert not prior_claims(tx, row["run_id"])
    def retry():
        try:
            return service.retry_run(row["mission_id"])
        except StorageError:
            return None
    with patch.object(WorktreeManager, "cleanup", side_effect=AssertionError("old worktree deletion")):
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: retry(), range(3)))
    assert sum(result is not None for result in results) == 1
    assert service._mission_row(row["mission_id"])["state"] == "APPROVED"
    assert graph.queue_entry(row["mission_id"])["entered_at"] and retained.read_text().startswith("Preserve")
    with graph.transaction() as tx:
        claims = prior_claims(tx, row["run_id"])
        assert len(claims) == 1 and claims[0].payload["retained_worktree"]
        assert claims[0].payload["evidence_check"] in ("position_unchanged", "reobserved")
        assert len(related(tx, claims[0].id, "receipt_of", "in")) == 1
    bad, _, _ = failed(service, payload, "retry-bad-approval", digest="wrong")
    rejected(MissionError, lambda: service.retry_run(bad["mission_id"]))
    bad, _, _ = failed(service, payload, "retry-bad-allocation", allocation_patch={"run_id": "another-run"})
    rejected(StorageError, lambda: service.retry_run(bad["mission_id"]))
    stale, _, _ = failed(service, payload, "retry-stale-blocker")
    set_blocked(graph, stale["mission_id"], "parked after fix exhaustion", expected_version=stale["workflow_version"])
    with patch.object(startup_reconcile, "load_recorded_identity", side_effect=AssertionError("parked file read")):
        rejected(StorageError, lambda: run_retry.retry(service, stale["mission_id"], restart_row=stale))
    unknown, _, _ = failed(service, payload, "retry-unknown")
    with patch.object(MissionService, "start_run", side_effect=RuntimeError("fixture callback interrupted")) as start:
        rejected(RuntimeError, lambda: service.retry_run(unknown["mission_id"]))
        service._observe(unknown["mission_id"], "RECOVERY_REQUIRED", trigger="launch_failed",
                         cursor=service._cursor(unknown["mission_id"]), blocked="launch failed: fixture")
        rejected(StorageError, lambda: service.retry_run(unknown["mission_id"]))
        assert start.call_count == 1
    return failed(service, payload, "retry-restore")[0]


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix="aos-run-retry-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, _ = scoped_identity(admin, "run retry")
        catalog = IdentityAdmin(admin)
        host, other = catalog.host(scope.workspace, "first"), catalog.host(scope.workspace, "other")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, reading), \
                    mission_services(database, scope, reader, project, other, root) as (alternate, _):
                payload = exercise_approval(service, reading, root, admin=admin)
                catalog.bind_checkout(scope.workspace, other, payload["repository"]["root"], project)
                with patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY):
                    row = checks(service, reading, alternate, payload)
                    cache_retry(service, payload)
                    unrelated_write(service, payload)
                    launch_retry(service, payload)
                with restored_native_fixture(binaries, admin, scope.workspace, root, BlobStore(root / "bodies"), []) as (restored, _):
                    restored_db = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
                    try:
                        recovery.fence_project(restored_db, scope, project, reason="fixture restore")
                        with mission_services(restored_db, scope, reader, project, host, root) as (fresh, _), \
                                patch.object(startup_reconcile, "load_recorded_identity", side_effect=AssertionError("restored process access")):
                            rejected(StorageError, lambda: fresh.retry_run(row["mission_id"]))
                    finally:
                        restored_db.close()
                with patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY):
                    def fenced(*_args, **_kwargs):
                        recovery.fence_project(database, scope, project, reason="fixture during retry")
                        service.graph.put_node("Event", {"kind": "fixture fresh epoch"}, {"creator": "fixture"})
                        return {"state": "APPROVED"}
                    with patch.object(MissionService, "start_run", side_effect=fenced):
                        rejected(StorageError, lambda: service.retry_run(row["mission_id"]))
                    rejected(StorageError, lambda: service.retry_run(row["mission_id"]))
            return {"atomic_retry_and_single_winner": True, "old_worktree_preserved": True,
                "approval_host_process_and_workflow_denials": True, "unknown_attempt_not_replayed": True,
                "fresh_local_fixture_supervisor_launched": True,
                "legacy_cache_retry_journaled_and_retained": True,
                "restore_and_callback_fencing": True, "providers_invoked": False, "production_connected": False}
        finally:
            database.close()


def unrelated_write(service, payload):
    row, _, _ = failed(service, payload, "retry-unrelated-write")
    original = run_retry.observe
    def changed_evidence(target, expected):
        observation = original(target, expected)
        service.graph.put_node("Event", {"kind": "fixture recovery evidence changed"}, {"creator": "fixture"})
        return observation
    with patch.object(run_retry, "observe", new=changed_evidence):
        view = service.retry_run(row["mission_id"])
    assert view["state"] == "APPROVED", view["state"]
    assert len(service.graph.produced_events(row["run_id"], kind="recovery.rerun")) == 1
    with service.graph.transaction() as tx:
        claims = prior_claims(tx, row["run_id"])
        assert len(claims) == 1
        evidence = claims[0].payload
        assert evidence["evidence_check"] == "reobserved" and evidence["reobservations"] >= 1
        assert evidence["observed_position"] != evidence["committed_position"]


def cache_retry(service, payload):
    payload = {**payload, 'writable_paths': [*payload['writable_paths'], 'retain.txt']}
    row, paths, retained = failed(service, payload, 'retry-legacy-cache')
    cache = retained.parent / '.pnpm-store/item'
    cache.parent.mkdir(); cache.write_text('fixture cache')
    paths.outcome.write_text(json.dumps({'status': 'cancelled', 'provider_group_dead': True}))
    reason = 'writable-path violation: writable_paths.violation:.pnpm-store/item'
    set_blocked(service.graph, row['mission_id'], reason, expected_version=row['workflow_version'])
    hint = service._recovery_eligibility(row['mission_id'])
    assert hint.retry_run == 'eligible', hint
    assert hint.reason.startswith('Dependency runtime changed:'), hint
    original = run_retry.observe
    def changed_cache_evidence(target, expected):
        observation = original(target, expected)
        (retained.parent / 'outside-approval').write_text('source change after inspection')
        return observation
    with patch.object(run_retry, 'observe', side_effect=changed_cache_evidence):
        rejected(StorageError, lambda: service.retry_run(row['mission_id']))
    (retained.parent / 'outside-approval').unlink()
    view = service.retry_run(row['mission_id'])
    assert view['state'] == 'APPROVED', view['state']
    assert cache.read_text() == 'fixture cache' and retained.is_file()
    with service.graph.transaction() as tx:
        claims = prior_claims(tx, row['run_id'])
        assert len(claims) == 1
        assert claims[0].payload['dependency_recovery']['cache_file_count'] == 1


def launch_retry(service, payload):
    row, _, retained = failed(service, payload, "retry-real-launch")
    handle = None
    service = MissionService(service.graph, state_root=service.state_root,
        engines={"stub": StubEngine(ledgered("exit 7"))}, oracle_transports={},
        persistence=PostgresServicePersistence(service.graph, host=service.registry.host, notification_channels=[]))
    try:
        view = service.retry_run(row["mission_id"])
        assert view["state"] == "RUNNING", (view["state"], view.get("blocked_reason"))
        current = service._mission_row(row["mission_id"])
        assert current["run_id"] != row["run_id"] and retained.is_file()
        handle = service.registry.get(current["run_id"])
        assert handle.wait(timeout_seconds=15)["status"] == "provider_failed"
        allocation = service.graph.require(current["run_id"]).payload["allocation"]
        assert Path(allocation["worktree_path"]).is_dir()
        assert allocation["worktree_path"] != str(retained.parent)
    finally:
        if handle is not None:
            handle.wait(timeout_seconds=35)
        service.notifier.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
