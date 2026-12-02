"""Disposable pipeline restart races and recovery denial, without providers."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.runner.process import ProcessHandle
from agentos.service import MissionService
from agentos.storage import pipeline_restart, startup_reconcile, recovery, pipeline_choice_service as journal
from agentos.errors import ServiceError
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.identity import IdentityAdmin
from agentos.workflow import ObservedEvent
from tools.postgres_core_proof import rejected
from tools.postgres_launch_recovery_proof import prepared
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture, proof_cli
from tools.postgres_startup_checks import IDENTITY


def create(service, label):
    _, attachment, _ = prepared(service, label)
    service.executor = Mock()
    service.executor.matching_supervisors.return_value = [attachment]
    service._reconcile_launch_reservations()
    with service.graph.transaction() as tx:
        tx.apply_workflow(ObservedEvent(mission_id=label, to_state="VERIFYING", trigger="verify_begin",
            expected_version=service._cursor(label).version, run_id=attachment.run_node_id))
    service.worker_started_at = time.time()
    service.previous_worker_heartbeat = {"at": service.worker_started_at - 0.1,
        "worker_started_at": service.worker_started_at - 1, "verifying_reviewing": [label]}
    service.drive_workflow_effects = Mock()
    return service._mission_row(label)


def exercise(service, reading, alternate):
    import psycopg
    graph = service.graph
    row = create(service, "pipeline-race")
    claim = lambda target=service, observed=row: target._claim_restart_recovery(
        row=observed, action="retry_pipeline", failure_at=service.worker_started_at)
    for target in (reading, alternate):
        target.worker_started_at = service.worker_started_at
        target.previous_worker_heartbeat = service.previous_worker_heartbeat
    rejected(psycopg.errors.InsufficientPrivilege, lambda: claim(reading))
    rejected(StorageError, lambda: claim(alternate))
    for changed in ({**row, "workflow_version": row["workflow_version"] - 1}, {**row, "run_id": "missing"}):
        rejected(StorageError, lambda: claim(observed=changed))
    rejected(StorageError, lambda: service._claim_restart_recovery(row=row, action="retry_run", failure_at=service.worker_started_at))
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", side_effect=RuntimeError("fixture claim edge failure")):
        rejected(RuntimeError, claim)
    assert graph.mutation_token() == before
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=False), patch.object(MissionService, "retry_pipeline") as retry:
        assert service.reconcile()[0]["reason"] == "storage.pipeline_restart_candidate_or_correlation_unavailable"
        retry.assert_not_called()
    calls = []
    def retry(bound, mission_id, **_kwargs):
        calls.append(mission_id)
        version = bound._cursor(mission_id).version
        with bound.graph.transaction() as tx:
            tx.apply_workflow(ObservedEvent(mission_id=mission_id, to_state="FAILED", trigger="verification_failed",
                expected_version=version, run_id=row["run_id"]))
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), patch.object(MissionService, "retry_pipeline", retry):
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: service.reconcile(), range(3)))
    assert calls == [row["mission_id"]]
    with graph.transaction() as tx:
        claims = pipeline_restart.prior_claims(tx, row["run_id"])
        assert len(claims) == 1
        assert len(pipeline_restart.related(tx, claims[0].id, "receipt_of", "in")) == 1
    row = create(service, "pipeline-unknown")
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), \
            patch.object(MissionService, "retry_pipeline", side_effect=RuntimeError("fixture interruption")) as retry:
        rejected(RuntimeError, service.reconcile)
        assert service.reconcile()[0]["action"] == "automatic_recovery_already_recorded"
        service.worker_started_at = time.time() + 0.001
        assert service.reconcile()[0]["reason"] == "storage.pipeline_restart_outcome_unknown"
        assert retry.call_count == 1
    return row


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix="aos-pipeline-restart-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "pipeline restart")
        catalog = IdentityAdmin(admin)
        host, other_host = catalog.host(scope.workspace, "first"), catalog.host(scope.workspace, "other")
        catalog.bind_checkout(scope.workspace, host, f"/fixture/{project}", project)
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            verification_operations(dsn, admin, database, scope, reader, private, host, other_host, root)
            with mission_services(database, scope, reader, project, host, root) as (service, reading), \
                    mission_services(database, scope, reader, project, other_host, root) as (alternate, _), \
                    patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY), \
                    patch.object(ProcessHandle, "outcome", return_value={"status": "succeeded"}):
                row = exercise(service, reading, alternate)
                changed_after_claim(service)
                beat_gap_correlation(service)
                blobs = BlobStore(root / "bodies")
                with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, _):
                    restored_db = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
                    try:
                        recovery.fence_project(restored_db, scope, project, reason="fixture restore")
                        with mission_services(restored_db, scope, reader, project, host, root) as (fresh, _):
                            fresh.worker_started_at = service.worker_started_at
                            fresh.previous_worker_heartbeat = service.previous_worker_heartbeat
                            fresh.drive_workflow_effects = Mock()
                            with patch.object(MissionService, "_pipeline_candidate_matches", side_effect=AssertionError("restored worktree access")):
                                assert fresh.reconcile()[0]["reason"] == "storage.startup_process_reconciliation_required"
                    finally:
                        restored_db.close()
                row = create(service, "pipeline-mid-fence")
                def retry(bound, mission_id, **_kwargs):
                    recovery.fence_project(database, scope, project, reason="fixture fence during retry")
                    bound.graph.put_node("Event", {"kind": "must-not-write"}, {"creator": "fixture"})
                with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), patch.object(MissionService, "retry_pipeline", retry):
                    result = service.reconcile()
                assert any(item.get("reason") == "storage.startup_worker_fenced" for item in result)
                rejected(StorageError, service.reconcile)
            return {"public_startup_single_claim": True, "claim_rollback_and_scope_denials": True,
                "changed_candidate_workflow_and_host_denied": True, "unknown_outcome_not_replayed": True,
                "cold_restore_and_mid_retry_fencing": True, "verification_operation_commit_and_claims": True,
                "verification_operation_authority_rejections": True,
                "historical_verification_collection_without_execution_authority": True,
                "prospective_redelivery_retained_commit_and_single_dispatch": True,
                "new_commands_require_prior_bound_terminal_results": True,
                "completed_operations_remain_pending_until_confirmed_cleanup": True,
                "normalization_reverification_uses_fresh_bound_operation": True,
                "create_observation_requires_current_writer_without_reexecution": True,
                "pipeline_retry_preserves_original_verification_operation": True,
                "changed_verifier_image_requires_settled_prior_operation": True,
                "pipeline_begun_after_the_last_beat_resumes_once": True,
                "providers_invoked": False, "production_connected": False}
        finally:
            database.close()


def verification_operations(dsn, admin, database, scope, reader, project, host, other_host, root):
    """Durable component records and single dispatch ownership on real isolated PG."""
    import psycopg
    from tools.postgres_approval_checks import exercise_approval
    from tools.postgres_pipeline_choices_proof import Candidate, prepare_manifest, lost_commit, Contention
    from agentos.storage.project_graph import ProjectGraph
    from agentos.storage.database import Scope
    from tests.support import git
    catalog = IdentityAdmin(admin)
    catalog.membership(scope.workspace, project, reader, "reader")
    catalog.bind_checkout(scope.workspace, host, f"/fixture/{project}", project)
    state = root / "verification-operations"
    state.mkdir()
    with ExitStack() as stack:
        service, reading = stack.enter_context(mission_services(database, scope, reader, project, host, state))
        alternate, _ = stack.enter_context(mission_services(database, scope, reader, project, other_host, state))
        stack.enter_context(patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY))
        stack.enter_context(patch.object(ProcessHandle, "outcome", return_value={"status": "succeeded"}))
        payload = exercise_approval(service, reading, state, admin=admin)

        def candidate(label):
            case = Candidate(service, state, payload, label)
            stack.callback(case.close)
            detail = prepare_manifest(case)
            journal.publish_manifest(case.public, case.run.id, detail)
            return case, journal.VerificationOperation(case.public, case.run.id)

        @contextmanager
        def operation_commit_fault(graph, *, committed):
            # Observation calls may open savepoints. Lose the acknowledgment
            # only at the outer write commit, after the intent or claim body.
            original = graph.transaction
            with lost_commit(graph, committed=committed):
                faulty = graph.transaction
                @contextmanager
                def transaction():
                    with (original if graph.database.transaction_active else faulty)() as tx:
                        yield tx
                graph.transaction = transaction
                yield

        body = {"image": "fixture@sha256:" + "1" * 64, "command_manifest_digest": "2" * 64,
                "expected_duration_seconds": 60, "polling_deadline": "2026-10-18T20:00:00Z"}
        case, operation = candidate("verification-durable")
        rejected(ServiceError, operation.require_execution_authority)
        intent = operation.record("verification.operation.intent", body)
        operation.require_execution_authority()
        assert not database.transaction_active
        assert reading.graph.require(intent.id).payload["binding"]["principal"] == str(scope.principal)
        assert operation.record("verification.operation.intent", body).id == intent.id
        # Reads and exact reuse never wait for the workspace writer lock.
        import threading
        from agentos.storage.database import require_project
        held, release = threading.Event(), threading.Event()
        def hold_writer_lock():
            with database.transaction(scope) as conn:
                require_project(conn, scope, project, write=True)
                held.set()
                release.wait(60)
        holder = threading.Thread(target=hold_writer_lock)
        holder.start()
        try:
            assert held.wait(10)
            started = time.monotonic()
            assert operation.lookup("verification.operation.intent").id == intent.id
            operation.require_execution_authority()
            assert operation.record("verification.operation.intent", body).id == intent.id
            assert time.monotonic() - started < 5, "a verification read waited for the writer lock"
        finally:
            release.set()
            holder.join()
        rejected(ServiceError, lambda: operation.record("verification.operation.intent", {**body, "image": "changed"}))
        assert operation.record("verification.operation.intent", body).id == intent.id
        for fields in ({"principal": "forged"}, {"epoch": -1}, {"run": "other"}, {"operation_id": "other"}):
            rejected(ServiceError, lambda: operation.record("verification.operation.intent", fields))
        with ThreadPoolExecutor(max_workers=3) as workers:
            claims = list(workers.map(lambda _: journal.VerificationOperation(case.public, case.run.id).claim_dispatch(), range(3)))
        assert sum(owned for _, owned in claims) == 1 and len({node.id for node, _ in claims}) == 1
        fresh = journal.VerificationOperation(case.public, case.run.id)
        assert fresh.operation_id == operation.operation_id and fresh.claim_dispatch()[1] is False
        operation.record("verification.operation.machine", {"machine_id": "disposable-cell"})
        operation.record("verification.command.intent", {"argv_digest": "3" * 64}, command_key="test:0")
        first = operation.claim_dispatch(command_key="test:0")
        assert first[1] and fresh.claim_dispatch(command_key="test:0") == (first[0], False)
        result = operation.record("verification.command.result", {"exit_code": 0, "evidence_ref": "fixture"}, command_key="test:0")
        assert fresh.lookup("verification.command.result", command_key="test:0").id == result.id
        rejected(ServiceError, lambda: operation.record("verification.command.result", {"exit_code": 1}, command_key="test:0"))
        rejected(ServiceError, lambda: operation.claim_dispatch(command_key="missing"))
        rejected(ServiceError, lambda: operation.record("verification.operation.dispatch", {}))
        rejected(ServiceError, lambda: operation.record("recovery.pipeline_resumed", {}))
        for action in (operation.require_execution_authority, lambda: operation.lookup("verification.operation.intent"),
                       operation.claim_dispatch, lambda: operation.record("verification.operation.intent", body)):
            with case.graph.transaction():
                rejected(ServiceError, action)
        rejected(psycopg.errors.InsufficientPrivilege, lambda: journal.VerificationOperation(reading, case.run.id))
        rejected(StorageError, lambda: journal.VerificationOperation(alternate, case.run.id))
        alien = ProjectGraph(database, Scope(scope.workspace, reader), service.graph.project)
        with patch.object(case.public, "graph", alien):
            rejected(ServiceError, operation.require_execution_authority)
        other_project = catalog.project(scope.workspace, "unrelated verification project")
        catalog.membership(scope.workspace, other_project, scope.principal, "owner")
        unrelated = ProjectGraph(database, scope, other_project)
        with patch.object(case.public, "graph", unrelated):
            rejected(ServiceError, lambda: journal.VerificationOperation(case.public, case.run.id))
        # A different authorized writer cannot assume the original principal's operation.
        catalog.membership(scope.workspace, project, reader, "writer")
        with patch.object(reading, "state_root", case.public.state_root):
            rejected(ServiceError, lambda: journal.VerificationOperation(reading, case.run.id).claim_dispatch())
        catalog.membership(scope.workspace, project, reader, "reader")

        for committed in (True, False):
            lost_case, lost = candidate(f"verification-commit-{committed}")
            with operation_commit_fault(lost_case.graph, committed=committed):
                if committed:
                    saved = lost.record("verification.operation.intent", body)
                else:
                    rejected(journal.JournalWriteInterrupted, lambda: lost.record("verification.operation.intent", body))
            if committed:
                assert lost.lookup("verification.operation.intent").id == saved.id
                with operation_commit_fault(lost_case.graph, committed=True):
                    claimed, owned = lost.claim_dispatch()
                assert owned is False and lost.claim_dispatch() == (claimed, False)
            else:
                with Contention(dsn, lost_case.graph, blocked=0) as contention:
                    rejected(journal.JournalWriteInterrupted, lambda: lost.record("verification.operation.intent", body))
                # Observation transactions are permitted; no intent or dispatch exists.
                assert lost.lookup("verification.operation.intent") is None
                rejected(ServiceError, lost.claim_dispatch)

        interrupted, uncertain = candidate("verification-dispatch-uncertain")
        uncertain.record("verification.operation.intent", body)
        with operation_commit_fault(interrupted.graph, committed=False):
            rejected(journal.JournalWriteInterrupted, uncertain.claim_dispatch)
        reconstructed = journal.VerificationOperation(interrupted.public, interrupted.run.id)
        rejected(journal.JournalWriteInterrupted, reconstructed.claim_dispatch)
        assert reconstructed.lookup("verification.operation.dispatch") is None
        rolled_back, atomic = candidate("verification-record-atomic")
        before = rolled_back.graph.mutation_token()
        with patch.object(GraphStore, "put_edge", side_effect=RuntimeError("fixture event edge failed")):
            rejected(RuntimeError, lambda: atomic.record("verification.operation.intent", body))
        assert rolled_back.graph.mutation_token() == before
        assert atomic.lookup("verification.operation.intent") is None
        atomic.record("verification.operation.intent", body)
        assert atomic.claim_dispatch()[1] is True
        retry_case, retry_intent = candidate("verification-first-intent-rollback")
        put_edge, failures = GraphStore.put_edge, []
        def transient_edge(tx, *args, **kwargs):
            if not failures:
                failures.append(True)
                raise psycopg.errors.SerializationFailure("fixture transient event linkage rollback")
            return put_edge(tx, *args, **kwargs)
        with patch.object(GraphStore, "put_edge", transient_edge):
            retried = retry_intent.record("verification.operation.intent", body)
        assert failures == [True]
        assert [node.id for node in retry_case.graph.produced_events(retry_case.run.id,
            kind="verification.operation.intent")] == [retried.id]
        assert retry_intent.lookup("verification.operation.dispatch") is None

        changed, changed_operation = candidate("verification-candidate-changed")
        changed_operation.record("verification.operation.intent", body)
        worktree = Path(changed.allocation.worktree_path)
        with (worktree / "app.py").open("a") as output:
            output.write("\n# Changed after intent publication.\n")
        rejected(ServiceError, changed_operation.claim_dispatch)  # Dirty HEAD is also refused.
        git(worktree, "add", "app.py")
        git(worktree, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", "changed candidate")
        rejected(ServiceError, changed_operation.claim_dispatch)
        missing = Candidate(service, state, payload, "verification-manifest-missing")
        stack.callback(missing.close)
        prepare_manifest(missing)
        rejected(ServiceError, lambda: journal.VerificationOperation(missing.public, missing.run.id))
        deferred, paused = candidate("verification-owner-deferred")
        paused.record("verification.operation.intent", body)
        row = deferred.public._mission_row(deferred.label)
        card, _ = deferred.public.delivery._pipeline_recovery_decision(row, observed_at=int(time.time()))
        journal.answer(deferred.public, decision=card, mission_id=deferred.label, choice="defer", approver="fixture-owner")
        rejected(StorageError, paused.claim_dispatch)

        duplicate, ambiguous = candidate("verification-ambiguous")
        published = duplicate.graph.produced_events(duplicate.run.id, kind=journal.MANIFEST_EVENT)[0]
        with duplicate.graph.transaction() as tx:
            journal._event_write(duplicate.run.id, journal.MANIFEST_EVENT,
                                 {k: v for k, v in published.payload.items() if k not in {"kind", "at"}})(tx)
        rejected(ServiceError, ambiguous.require_execution_authority)
        revoked, invalid = candidate("verification-revoked")
        invalid.record("verification.operation.intent", body)
        revoked.graph.put_node("Receipt", {"effect": "access_grant_revocation",
            "approving_answer_id": invalid.bound["authority"]}, {"creator": "fixture-owner"})
        rejected(ServiceError, invalid.claim_dispatch)
        moved, stale = candidate("verification-superseded")
        stale.record("verification.operation.intent", body)
        with moved.graph.transaction() as tx:
            tx.apply_workflow(ObservedEvent(mission_id=moved.label, to_state="FAILED", trigger="verification_failed",
                expected_version=moved.public._cursor(moved.label).version, run_id=moved.run.id))
        moved.public.cancel(moved.label, superseded_by=case.label, reason={"tag": "other", "note": "fixture supersession"})
        rejected(ServiceError, stale.claim_dispatch)
        with case.graph.transaction() as tx:
            overall = tx.put_node("Receipt", {"effect": "restart_recovery", "run": case.run.id,
                "mission": case.label}, {"creator": "fixture"})
            tx.put_edge(overall.id, case.run.id, "receipt_of")
        operation.record("verification.operation.result", {"status": "collected", "evidence_ref": result.id})
        with case.graph.transaction() as tx:
            rejected(StorageError, lambda: pipeline_restart.require_settled(tx, case.run.id))
            assert not pipeline_restart.related(tx, overall.id, "receipt_of", "in")
        verification_command_order(candidate, body, operation_commit_fault)
        with patch.dict(os.environ, {"AGENTOS_FLY_CHECK_IMAGE": body["image"]}):
            verification_retry_identity(candidate, body)
        normalization_operations(candidate, body)
        machine_observer = verification_machine_collection(candidate, body, reading, unrelated)
        observer = verification_observations(candidate, body, reading, unrelated, operation_commit_fault)
        redelivery_operations(service, reading, catalog, operation_commit_fault)
        recovery.fence_project(database, scope, project, reason="disposable verification operation epoch proof")
        rejected(StorageError, operation.require_execution_authority)
        rejected(StorageError, lambda: journal.unresolved_verification_operations(service))
        rejected(StorageError, lambda: observer.lookup("verification.operation.intent"))
        rejected(StorageError, lambda: observer.record_result({"exit_code": 0}, command_key="new-epoch"))
        rejected(StorageError, lambda: observer.record_cleanup({"machine_id": "fixture-new-epoch", "confirmed_absent": True}))
        rejected(StorageError, machine_observer.require_collection_authority)
        rejected(StorageError, lambda: machine_observer.record_machine({"machine_id": "cell0001"}))
        with mission_services(database, scope, reader, project, host, state) as (current, _):
            historical = journal.VerificationObservation(current, observer.run_id, observer.operation_id)
            collected = historical.record_result({"exit_code": 0}, command_key="new-epoch")
            assert collected.payload["binding"]["epoch"] != collected.payload["collection"]["epoch"]
            assert collected.payload["binding"] == observer.bound
            with current.graph.transaction() as tx:
                rejected(StorageError, lambda: pipeline_restart.require_settled(tx, observer.run_id))
        journal._attempts.clear()


def verification_retry_identity(candidate, intent_body):
    """Same-image retries reconnect while the cell exists; a deleted cell or an image rollover gets a fresh operation."""
    from agentos.manifest import generate_manifest, manifest_observation_payload
    from tools.postgres_pipeline_choices_proof import refused
    from tests.support import git
    class Captured(Exception):
        pass
    def retry(case):
        captured = []
        def runner(**kwargs):
            captured.append(kwargs["operation_factory"]())
            raise Captured
        with patch("agentos.candidate_pipeline.verification_runner", side_effect=runner):
            rejected(Captured, lambda: case.public.retry_pipeline(
                case.label, _expected_row=case.public._mission_row(case.label)))
        return captured[0]
    for mode in ("active", "finished", "cleaned"):
        completed = mode != "active"
        case, operation = candidate(f"retry-operation-identity-{mode}")
        original_intent = operation.record("verification.operation.intent", intent_body)
        assert operation.claim_dispatch()[1]
        operation.record_machine({"machine_id": "fixture-retry-cell"})
        operation.record("verification.command.intent", {"argv_digest": "first"}, command_key="first")
        original_claim, owned = operation.claim_dispatch(command_key="first")
        assert owned
        terminal = None
        if completed:
            terminal = operation.record("verification.command.result", {"exit_code": 0}, command_key="first")
            operation.record("verification.operation.result", {"status": "collected"})
        if mode == "cleaned":
            operation.record("verification.operation.cleanup", {"machine_id": "fixture-retry-cell", "confirmed_absent": True})
        prior = case.public._mission_row(case.label)
        resumed = retry(case)
        current = case.public._mission_row(case.label)
        assert current["workflow_version"] > prior["workflow_version"]
        assert len(case.graph.produced_events(case.run.id, kind=journal.MANIFEST_EVENT)) == 2
        if mode == "cleaned":
            # The cell is confirmed deleted, so the operation is settled and can run nothing
            # more. Reconnecting to it asked the provider for the deleted cell and failed
            # with check_cell.machine_lost on every retry (2026-11-11).
            assert resumed.operation_id != operation.operation_id
            fresh = resumed.record("verification.operation.intent", intent_body)
            assert fresh.id != original_intent.id and resumed.claim_dispatch()[1]
            assert resumed.lookup("verification.command.result", command_key="first") is None
            repeated = journal.VerificationOperation(case.public, case.run.id)
            assert repeated.operation_id == resumed.operation_id and not repeated.claim_dispatch()[1]
            assert len(case.graph.produced_events(case.run.id, kind="verification.operation.intent")) == 2
            continue
        assert resumed.operation_id == operation.operation_id, (
            "retry minted a new operation for the same candidate", operation.operation_id, resumed.operation_id)
        assert resumed.bound == operation.bound
        assert resumed.record("verification.operation.intent", intent_body).id == original_intent.id
        assert resumed.claim_dispatch(command_key="first") == (original_claim, False)
        if terminal is not None:
            assert resumed.lookup("verification.command.result", command_key="first").id == terminal.id
        else:
            resumed.record("verification.command.intent", {"argv_digest": "later"}, command_key="later")
            rejected(ServiceError, lambda: resumed.claim_dispatch(command_key="later"))
        assert len(case.graph.produced_events(case.run.id, kind="verification.operation.intent")) == 1
        if completed:
            # Legacy forks with two valid identities are ambiguous, even if one finished.
            from agentos.ids import content_digest
            latest = next(node for node in case.graph.produced_events(case.run.id, kind=journal.MANIFEST_EVENT)
                          if node.payload["publication"]["workflow_version"] == current["workflow_version"])
            binding = {**latest.payload["publication"], "manifest_id": latest.id,
                       "principal": operation.bound["principal"], "host": operation.bound["host"]}
            identity = content_digest({key: binding[key] for key in ("scope", "run", "manifest_id")})
            with case.graph.transaction() as tx:
                journal._event_write(case.run.id, "verification.operation.intent", {"operation_id": identity,
                    "binding": binding, "data": intent_body, "command_id": None, "command_key": None})(tx)
            refused(ServiceError, "verification.operation_identity_ambiguous",
                    lambda: journal.VerificationOperation(case.public, case.run.id))
    for change in ("settled", "settled-same-image", "active", "cleanup", "lost", "lost-same-image", "missing-current",
                   "malformed-current", "missing-old", "malformed-old"):
        case, original = candidate(f"retry-operation-image-{change}")
        old_body = dict(intent_body)
        if change == "missing-old":
            old_body.pop("image")
        elif change == "malformed-old":
            old_body["image"] = "mutable:latest"
        intent = original.record("verification.operation.intent", old_body)
        assert original.claim_dispatch()[1]
        original.record_machine({"machine_id": "fixture-image-cell"})
        original.record("verification.command.intent", {"argv_digest": "prior"}, command_key="prior")
        assert original.claim_dispatch(command_key="prior")[1]
        if change.startswith("lost"):
            # The cell was deleted before "prior" reported: collection declares the command lost.
            collector = journal.VerificationObservation(case.public, case.run.id, original.operation_id)
            collector.record_result({"status": "collected", journal.LOST_COMMANDS: ["prior"]})
            collector.record_cleanup({"machine_id": "fixture-image-cell", "confirmed_absent": True})
        elif change in ("settled", "settled-same-image", "cleanup"):
            # The image-name cases keep a live cell: an unreadable image name is not an
            # image change, so the retry reconnects to the unfinished operation.
            original.record("verification.command.result", {"exit_code": 1}, command_key="prior")
            original.record("verification.operation.result", {"status": "collected"})
            if change != "cleanup":
                original.record("verification.operation.cleanup", {"machine_id": "fixture-image-cell", "confirmed_absent": True})
        retained = [(node.id, node.digest) for kind in journal.VERIFICATION_OPERATION_EVENTS
                    for node in case.graph.produced_events(case.run.id, kind=kind)]
        image = {"missing-current": "", "malformed-current": "mutable:latest",
                 "lost-same-image": intent_body["image"],
                 "settled-same-image": intent_body["image"]}.get(change, "fixture@sha256:" + "2" * 64)
        with patch.dict(os.environ, {"AGENTOS_FLY_CHECK_IMAGE": image}):
            if change in ("active", "cleanup"):
                refused(ServiceError, "verification.operation_previous_unknown", lambda: retry(case))
            else:
                resumed = retry(case)
                if change in ("settled", "settled-same-image", "lost", "lost-same-image"):
                    # A deleted cell is never reconnected to, even on the same image:
                    # a lost one, or one whose cleanup is confirmed after its result.
                    assert resumed.operation_id != original.operation_id
                    fresh = resumed.record("verification.operation.intent", {**intent_body, "image": image})
                    assert fresh.id != intent.id and resumed.claim_dispatch()[1]
                    repeated = journal.VerificationOperation(case.public, case.run.id)
                    assert repeated.operation_id == resumed.operation_id and not repeated.claim_dispatch()[1]
                    assert len(case.graph.produced_events(case.run.id, kind="verification.operation.intent")) == 2
                else:
                    assert resumed.operation_id == original.operation_id
                    assert resumed.lookup("verification.operation.intent").id == intent.id
        assert all(case.graph.require(identity).digest == digest for identity, digest in retained)
    for changed in ("approval", "head", "cleanup"):
        case, original = candidate(f"retry-operation-change-{changed}")
        original.record("verification.operation.intent", intent_body)
        assert original.claim_dispatch()[1]
        original.record_machine({"machine_id": "fixture-prior-cell"})
        original.record("verification.command.intent", {"argv_digest": "prior"}, command_key="prior")
        assert original.claim_dispatch(command_key="prior")[1]
        if changed == "cleanup":
            original.record("verification.command.result", {"exit_code": 0}, command_key="prior")
            original.record("verification.operation.result", {"status": "collected"})
        if changed == "approval":
            decisions = [node for _, node in case.graph.neighbors(case.label, edge_type="decides", direction="in")
                         if node.type == "Decision" and node.payload.get("mission_digest") == original.bound["authority_digest"]]
            answer = case.graph.put_node("Answer", {"choice": "approve", "digest": original.bound["authority_digest"],
                "base_commit": original.bound["authority_base"]}, {"creator": "fixture-owner"})
            case.graph.put_edge(answer.id, decisions[0].id, "answers")
        else:
            path = Path(case.allocation.worktree_path) / "app.py"
            with path.open("a") as stream:
                stream.write("# A different candidate cannot hide the prior effect.\n")
            git(path.parent, "add", "app.py")
            git(path.parent, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "new candidate")
        head = case.manager.observe_head(case.allocation)
        detail = manifest_observation_payload(generate_manifest(case.allocation.worktree_path,
            case.allocation.base_commit, head), {}, stage="pre_verification")
        journal.publish_manifest(case.public, case.run.id, detail)
        refused(ServiceError, "verification.operation_previous_unknown",
                lambda: journal.VerificationOperation(case.public, case.run.id))
        assert len(case.graph.produced_events(case.run.id, kind="verification.operation.intent")) == 1
        if changed == "cleanup":
            journal.VerificationObservation(case.public, case.run.id, original.operation_id).record_cleanup(
                {"machine_id": "fixture-prior-cell", "confirmed_absent": True})
            replacement = journal.VerificationOperation(case.public, case.run.id)
            assert replacement.operation_id != original.operation_id


def normalization_operations(candidate, intent_body):
    """Real normalization commits a new head and reverify constructs its new native operation."""
    from agentos.candidate_pipeline_factory import for_service
    from agentos.manifest import generate_manifest, manifest_observation_payload
    from tests.support import git

    class Captured(Exception):
        pass

    def normalized(label):
        case, old = candidate(label)
        old.record("verification.operation.intent", intent_body)
        assert old.claim_dispatch()[1]
        old.record("verification.operation.machine", {"machine_id": "fixture-old-head"})
        old.record("verification.command.intent", {"argv_digest": "old"}, command_key="old")
        assert old.claim_dispatch(command_key="old")[1]
        old.record("verification.command.result", {"exit_code": 0}, command_key="old")
        terminal = old.record("verification.operation.result", {"status": "collected"})
        old.record("verification.operation.cleanup", {"machine_id": "fixture-old-head", "confirmed_absent": True})
        pipeline = for_service(case.public, MissionService, case.label, case.run, case.allocation, case.manager,
            dict(case.body), amendment=None, verify_trigger="verify_begin", verify_actor="agentos")
        assert pipeline.admit().disposition is None and pipeline._bind_manifest(enforce=True) is None
        with case.graph.transaction() as tx:
            tx.apply_workflow(ObservedEvent(mission_id=case.label, to_state="REVIEWING", trigger="review_begin",
                expected_version=case.public._cursor(case.label).version, run_id=case.run.id))
        path = Path(case.allocation.worktree_path) / "app.py"
        with path.open("a") as stream:
            stream.write("# Normalized after first verification.\n")
        assert pipeline.normalize().disposition is None
        head = case.manager.observe_head(case.allocation)
        assert head != old.bound["head_commit"] and not case.manager.is_dirty(case.allocation)
        pipeline._runner = Mock(run=Mock(side_effect=AssertionError("closed old runner reused")))
        captured = []
        def runner(**kwargs):
            captured.append(kwargs["operation_factory"]())
            raise Captured
        with patch("agentos.candidate_pipeline.verification_runner", side_effect=runner):
            rejected(Captured, pipeline.reverify)
        [fresh] = captured
        assert fresh.operation_id != old.operation_id and fresh.bound["head_commit"] == head
        assert fresh.bound["state"] == "REVIEWING"
        publication = case.graph.require(fresh.bound["manifest_id"])
        assert publication.payload["stage"] == "post_verification"
        assert publication.payload["head_commit"] == head
        assert case.graph.require(terminal.id).payload["binding"]["head_commit"] == old.bound["head_commit"]
        fresh.record("verification.operation.intent", intent_body)
        assert fresh.claim_dispatch()[1]
        return case, fresh

    case, fresh = normalized("normalization-fresh-operation")
    path = Path(case.allocation.worktree_path) / "app.py"
    clean = path.read_text()
    path.write_text(clean + "# dirty\n")
    rejected(ServiceError, fresh.require_execution_authority)
    path.write_text(clean)
    fresh.require_execution_authority()
    with case.graph.transaction() as tx:
        wrong = tx.put_node("Run", dict(case.run.payload), {"creator": "fixture", "mission": case.label})
        tx.put_edge(case.label, wrong.id, "executed_as")
    rejected(ServiceError, lambda: journal.VerificationOperation(case.public, wrong.id))
    path.write_text(clean + "# moved\n")
    git(path.parent, "add", "app.py")
    git(path.parent, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "moved head")
    rejected(ServiceError, fresh.require_execution_authority)
    revoked, denied = normalized("normalization-revoked")
    revoked.graph.put_node("Receipt", {"effect": "access_grant_revocation",
        "approving_answer_id": denied.bound["authority"]}, {"creator": "fixture-owner"})
    rejected(ServiceError, denied.require_execution_authority)
    nonpost, _ = candidate("normalization-wrong-stage")
    with nonpost.graph.transaction() as tx:
        tx.apply_workflow(ObservedEvent(mission_id=nonpost.label, to_state="REVIEWING", trigger="review_begin",
            expected_version=nonpost.public._cursor(nonpost.label).version, run_id=nonpost.run.id))
    detail = manifest_observation_payload(generate_manifest(nonpost.allocation.worktree_path,
        nonpost.allocation.base_commit, nonpost.manager.observe_head(nonpost.allocation)), {}, stage="pre_verification")
    journal.publish_manifest(nonpost.public, nonpost.run.id, detail)
    rejected(ServiceError, lambda: journal.VerificationOperation(nonpost.public, nonpost.run.id))


def verification_machine_collection(candidate, intent_body, reading, unrelated):
    """A lost create response is observed under writer authority, even after approval revocation."""
    import psycopg
    from agentos.runner.fly_verify import FlyVerificationRunner, reconcile_verifications
    from tests.test_fly_verify import FakeTransport, CELL_IMAGE
    from tools.postgres_pipeline_choices_proof import refused
    case, operation = candidate("collection-machine-reuse")
    operation.record("verification.operation.intent", intent_body)
    assert operation.claim_dispatch()[1]
    observer = journal.VerificationObservation(case.public, case.run.id, operation.operation_id)
    observer.require_collection_authority()
    retained = observer.record_machine({"machine_id": "fixture-observed-machine"})
    assert retained.payload["collection"]["principal"] == str(case.graph.scope.principal)
    assert operation.record_machine({"machine_id": "fixture-observed-machine"}).id == retained.id
    rejected(ServiceError, lambda: operation.record_machine({"machine_id": "other-machine"}))
    lost, pending = candidate("collection-machine-after-revocation")
    transport = FakeTransport()
    transport.operation = pending
    transport.lose_create_response = True
    runner = FlyVerificationRunner(output_root=Path(lost.run.payload["run_dir"]) / "verification",
        worktree=lost.allocation.worktree_path, repository_root=lost.allocation.repository_root,
        state_root=lost.public.state_root, app="fixture-check-cell", operation=pending,
        transport=transport, image=CELL_IMAGE)
    manifest = lost.graph.require(pending.bound["manifest_id"]).payload
    rejected(RuntimeError, lambda: runner.run(argv=["true"], cwd=Path(lost.allocation.worktree_path),
        base_commit=manifest["base_commit"], head_commit=manifest["head_commit"],
        manifest_digest=manifest["manifest_digest"], manifest=dict(manifest["manifest"])))
    runner.close()
    assert pending.lookup("verification.operation.machine") is None
    lost.graph.put_node("Receipt", {"effect": "access_grant_revocation",
        "approving_answer_id": pending.bound["authority"]}, {"creator": "fixture-owner"})
    observer = journal.VerificationObservation(lost.public, lost.run.id, pending.operation_id)
    reader = journal.VerificationObservation(reading, lost.run.id, pending.operation_id)
    before = len(transport.calls)
    rejected(psycopg.errors.InsufficientPrivilege, reader.require_collection_authority)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reconcile_verifications(reading, transport=transport))
    assert len(transport.calls) == before  # No collection/cleanup effect before writer admission.
    prior_state = lost.public._mission_row(lost.label)
    with lost.graph.transaction() as tx:
        overall = tx.put_node("Receipt", {"effect": "restart_recovery", "run": lost.run.id,
            "mission": lost.label}, {"creator": "fixture"})
        tx.put_edge(overall.id, lost.run.id, "receipt_of")
    findings = reconcile_verifications(lost.public, transport=transport)
    [finding] = [item for item in findings if item["operation_id"] == pending.operation_id]
    assert finding["action"] == "verification_observed" and finding["commands"] == []
    attached = observer.lookup("verification.operation.machine")
    assert attached.payload["data"] == {"machine_id": "cell0001"}
    assert observer.record_machine({"machine_id": "cell0001"}).id == attached.id
    rejected(ServiceError, lambda: observer.record_machine({"machine_id": "different-cell"}))
    with patch.object(lost.public, "graph", unrelated):
        rejected(ServiceError, observer.require_collection_authority)
    assert sum(call[0] == "POST" for call in transport.calls) == 1
    assert not transport.execs and not any(call[0] == "DELETE" for call in transport.calls)
    assert lost.public._mission_row(lost.label) == prior_state
    with lost.graph.transaction() as tx:
        rejected(StorageError, lambda: pipeline_restart.require_settled(tx, lost.run.id))
        assert not pipeline_restart.related(tx, overall.id, "receipt_of", "in")
    unclaimed, no_dispatch = candidate("collection-machine-without-dispatch")
    no_dispatch.record("verification.operation.intent", intent_body)
    unowned = journal.VerificationObservation(unclaimed.public, unclaimed.run.id, no_dispatch.operation_id)
    rejected(ServiceError, lambda: unowned.record_machine({"machine_id": "unowned"}))
    assert unowned.lookup("verification.operation.machine") is None
    cached, cached_operation = candidate("collection-cached-after-cell-gone")
    cached_transport = FakeTransport()
    cached_transport.operation = cached_operation
    retained_runner = FlyVerificationRunner(output_root=Path(cached.run.payload["run_dir"]) / "verification",
        worktree=cached.allocation.worktree_path, repository_root=cached.allocation.repository_root,
        state_root=cached.public.state_root, app="fixture-check-cell", operation=cached_operation,
        transport=cached_transport, image=CELL_IMAGE)
    manifest = cached.graph.require(cached_operation.bound["manifest_id"]).payload
    observation = retained_runner.run(argv=["true"], cwd=Path(cached.allocation.worktree_path),
        base_commit=manifest["base_commit"], head_commit=manifest["head_commit"],
        manifest_digest=manifest["manifest_digest"], manifest=dict(manifest["manifest"]))
    assert observation.ok
    retained_runner.close()  # Simulate loss before overall completion, after both command results committed.
    cached_transport.machines.clear()
    cached_transport.calls.clear()
    cached_transport.execs.clear()
    cached_transport.reads.clear()
    cached.graph.put_node("Receipt", {"effect": "access_grant_revocation",
        "approving_answer_id": cached_operation.bound["authority"]}, {"creator": "fixture-owner"})
    before = cached.graph.mutation_token()
    findings = reconcile_verifications(cached.public, transport=cached_transport)
    [finding] = [item for item in findings if item["operation_id"] == cached_operation.operation_id]
    assert finding["action"] == "verification_observed" and len(finding["commands"]) == 2
    assert all(command["state"] == "collected" for command in finding["commands"])
    assert (cached_transport.calls, cached_transport.execs, cached_transport.reads) == ([], [], [])
    assert cached.graph.mutation_token() == before
    failed, failed_operation = candidate("collection-known-collector-failure")
    failed_transport = FakeTransport()
    failed_transport.operation = failed_operation
    def collector_failure(terminal):
        if terminal["action"] == "run":
            terminal["collector"] = {"exit_code": 1, "error": "fixture preparation failed"}
        return terminal
    failed_transport.shape = collector_failure
    failed_runner = FlyVerificationRunner(output_root=Path(failed.run.payload["run_dir"]) / "verification",
        worktree=failed.allocation.worktree_path, repository_root=failed.allocation.repository_root,
        state_root=failed.public.state_root, app="fixture-check-cell", operation=failed_operation,
        transport=failed_transport, image=CELL_IMAGE)
    manifest = failed.graph.require(failed_operation.bound["manifest_id"]).payload
    from agentos.runner.fly_verify import CheckCellError
    rejected(CheckCellError, lambda: failed_runner.run(argv=["true"], cwd=Path(failed.allocation.worktree_path),
        base_commit=manifest["base_commit"], head_commit=manifest["head_commit"],
        manifest_digest=manifest["manifest_digest"], manifest=dict(manifest["manifest"])))
    failed_runner.close()
    state = failed.public._mission_row(failed.label)
    findings = reconcile_verifications(failed.public, transport=failed_transport)
    [finding] = [item for item in findings if item.get("operation_id") == failed_operation.operation_id]
    assert finding["action"] == "verification_cleanup_confirmed", finding
    observer = journal.VerificationObservation(failed.public, failed.run.id, failed_operation.operation_id)
    assert observer.lookup("verification.operation.result") is not None
    assert observer.lookup("verification.operation.cleanup").payload["data"]["confirmed_absent"] is True
    assert failed.public._mission_row(failed.label) == state
    # A cell deleted before its command reported: the command is lost for good.
    gone, gone_operation = candidate("collection-cell-deleted")
    gone_transport = FakeTransport()
    gone_transport.operation = gone_operation
    gone_transport.lose_start_response = True
    gone_runner = FlyVerificationRunner(output_root=Path(gone.run.payload["run_dir"]) / "verification",
        worktree=gone.allocation.worktree_path, repository_root=gone.allocation.repository_root,
        state_root=gone.public.state_root, app="fixture-check-cell", operation=gone_operation,
        transport=gone_transport, image=CELL_IMAGE)
    manifest = gone.graph.require(gone_operation.bound["manifest_id"]).payload
    rejected(RuntimeError, lambda: gone_runner.run(argv=["true"], cwd=Path(gone.allocation.worktree_path),
        base_commit=manifest["base_commit"], head_commit=manifest["head_commit"],
        manifest_digest=manifest["manifest_digest"], manifest=dict(manifest["manifest"])))
    gone_runner.close()
    gone_transport.machines.clear()
    gone_transport.calls.clear()
    gone_transport.execs.clear()
    watcher = journal.VerificationObservation(gone.public, gone.run.id, gone_operation.operation_id)
    def swept():
        return [item for item in reconcile_verifications(gone.public, transport=gone_transport, run_id=gone.run.id)
                if item["operation_id"] == gone_operation.operation_id]
    # While the Build is still in the pipeline on this Run, nothing is settled.
    [finding] = swept()
    assert finding["action"] == "verification_observed", finding
    assert sorted(command["state"] for command in finding["commands"]) == ["collected", "lost"], finding
    assert watcher.lookup("verification.operation.result") is None
    with gone.graph.transaction() as tx:
        refused(ServiceError, "verification.operation_previous_unknown", lambda: journal._require_operations_settled(
            gone.public, tx, gone.run.id, [(watcher.intent, gone_operation.operation_id, gone_operation.bound)]))
    # Once it has left the pipeline, the deleted cell settles the lost command.
    row = gone.public._mission_row(gone.label)
    with patch.object(gone.public, "_mission_row", return_value={**row, "state": "RECOVERY_REQUIRED"}):
        [finding] = swept()
    assert finding["action"] == "verification_cell_lost", finding
    [lost_key] = watcher.lookup("verification.operation.result").payload["data"][journal.LOST_COMMANDS]
    assert lost_key.startswith("run:")
    assert watcher.lookup("verification.operation.cleanup").payload["data"]["confirmed_absent"] is True
    assert not gone_transport.execs and not any(call[0] in ("POST", "DELETE") for call in gone_transport.calls)
    with gone.graph.transaction() as tx:
        journal._require_operations_settled(
            gone.public, tx, gone.run.id, [(watcher.intent, gone_operation.operation_id, gone_operation.bound)])
        assert journal._cell_lost(tx, gone.run.id, gone_operation.operation_id, gone_operation.bound)
    assert swept() == []
    return observer


def verification_command_order(candidate, intent_body, commit_fault):
    """Serialize different command claims; reconnecting an existing claim never owns it."""
    from tools.postgres_pipeline_choices_proof import refused
    case, operation = candidate("verification-command-order")
    operation.record("verification.operation.intent", intent_body)
    assert operation.claim_dispatch()[1]
    operation.record("verification.operation.machine", {"machine_id": "fixture-serial-cell"})
    for key in ("left", "right", "later"):
        operation.record("verification.command.intent", {"argv_digest": key}, command_key=key)
    def compete(key):
        fresh = journal.VerificationOperation(case.public, case.run.id)
        try:
            record, owned = fresh.claim_dispatch(command_key=key)
            return key, record, owned
        except ServiceError as exc:
            assert exc.code == "verification.operation_prior_command_unknown", exc
            return key, None, False
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(compete, ("left", "right")))
    [(first, record, _)] = [claim for claim in claims if claim[2]]
    second = "right" if first == "left" else "left"
    assert len(case.graph.produced_events(case.run.id, kind="verification.command.dispatch")) == 1
    for _ in range(5):
        refused(ServiceError, "verification.operation_prior_command_unknown",
                lambda: operation.claim_dispatch(command_key=second))
    assert operation.claim_dispatch(command_key=first) == (record, False)
    # A known failure is terminal evidence, not an inferred successful command.
    operation.record("verification.command.result", {"exit_code": 7}, command_key=first)
    next_record, owned = operation.claim_dispatch(command_key=second)
    assert owned and operation.claim_dispatch(command_key=first) == (record, False)
    with commit_fault(case.graph, committed=False):
        rejected(journal.JournalWriteInterrupted, lambda: operation.record(
            "verification.command.result", {"exit_code": 0}, command_key=second))
    fresh = journal.VerificationOperation(case.public, case.run.id)
    refused(ServiceError, "verification.operation_prior_command_unknown",
            lambda: fresh.claim_dispatch(command_key="later"))
    assert fresh.claim_dispatch(command_key=second) == (next_record, False)
    with case.graph.transaction() as tx:
        overall = tx.put_node("Receipt", {"effect": "restart_recovery", "run": case.run.id,
            "mission": case.label}, {"creator": "fixture"})
        tx.put_edge(overall.id, case.run.id, "receipt_of")
        rejected(StorageError, lambda: pipeline_restart.require_settled(tx, case.run.id))
    lost_case, lost = candidate("verification-command-claim-ack-lost")
    lost.record("verification.operation.intent", intent_body)
    assert lost.claim_dispatch()[1]
    lost.record("verification.operation.machine", {"machine_id": "fixture-lost-ack-cell"})
    for key in ("unknown", "new"):
        lost.record("verification.command.intent", {"argv_digest": key}, command_key=key)
    with commit_fault(lost_case.graph, committed=True):
        unknown, owned = lost.claim_dispatch(command_key="unknown")
    assert not owned and lost.claim_dispatch(command_key="unknown") == (unknown, False)
    refused(ServiceError, "verification.operation_prior_command_unknown", lambda: lost.claim_dispatch(command_key="new"))
    # A result for the same command ID under another binding cannot settle it.
    with lost_case.graph.transaction() as tx:
        journal._event_write(lost.run_id, "verification.command.result", {
            "operation_id": lost.operation_id, "command_id": lost.command_id("unknown"), "command_key": "unknown",
            "binding": {**lost.bound, "head_commit": "different"}, "data": {"exit_code": 0}})(tx)
    refused(ServiceError, "verification.operation_record_conflict", lambda: lost.claim_dispatch(command_key="new"))
    assert lost.claim_dispatch(command_key="unknown") == (unknown, False)
    with case.graph.transaction() as tx:
        assert not pipeline_restart.related(tx, overall.id, "receipt_of", "in")


def verification_observations(candidate, intent_body, reading, unrelated, commit_fault):
    """Collect already-produced evidence after authority/state changes, with no effects."""
    import psycopg
    case, operation = candidate("verification-observation")
    operation.record("verification.operation.intent", intent_body)
    assert operation.claim_dispatch()[1]
    machine = operation.record("verification.operation.machine", {"machine_id": "fixture-observed-cell"})
    operation.record("verification.command.intent", {"argv_digest": "4" * 64}, command_key="existing")
    assert operation.claim_dispatch(command_key="existing")[1]
    existing = operation.record("verification.command.result", {"exit_code": 0}, command_key="existing")
    operation.record("verification.command.intent", {"argv_digest": "4" * 64}, command_key="revoked")
    assert operation.claim_dispatch(command_key="revoked")[1]
    observer = journal.VerificationObservation(case.public, case.run.id, operation.operation_id)
    def pending(key):
        subject, execution = candidate(f"verification-observation-{key}")
        execution.record("verification.operation.intent", intent_body)
        assert execution.claim_dispatch()[1]
        execution.record("verification.operation.machine", {"machine_id": f"fixture-{key}"})
        execution.record("verification.command.intent", {"argv_digest": "4" * 64}, command_key=key)
        assert execution.claim_dispatch(command_key=key)[1]
        return subject, execution, journal.VerificationObservation(subject.public, subject.run.id, execution.operation_id)
    advanced_case, advanced_operation, resumed = pending("advanced")
    ack_case, _, acknowledged = pending("ack-lost")
    uncertain_case, _, uncertain = pending("uncertain")
    epoch_case, _, epoch_observer = pending("new-epoch")
    recorded = {node.id: node.digest for _, node in case.graph.neighbors(case.run.id, edge_type="produced")}
    before = case.graph.mutation_token()
    assert observer.lookup("verification.operation.machine").id == machine.id
    assert observer.record_result({"exit_code": 0}, command_key="existing").id == existing.id
    assert case.graph.mutation_token() == before
    for method in ("claim_dispatch", "require_execution_authority", "record"):
        assert not hasattr(observer, method)
    case.graph.put_node("Receipt", {"effect": "access_grant_revocation",
        "approving_answer_id": operation.bound["authority"]}, {"creator": "fixture-owner"})
    rejected(ServiceError, operation.require_execution_authority)
    state = case.public._mission_row(case.label)
    revoked = observer.record_result({"exit_code": 0, "evidence_ref": "fixture-verified-output"}, command_key="revoked")
    assert revoked.payload["binding"] == operation.bound
    assert revoked.payload["collection"] == {"principal": str(case.graph.scope.principal),
        "host": str(case.public.registry.host), "epoch": case.public.registry.epoch, "intent_event": observer.intent.id}
    assert case.public._mission_row(case.label) == state
    with advanced_case.graph.transaction() as tx:
        tx.apply_workflow(ObservedEvent(mission_id=advanced_case.label, to_state="FAILED", trigger="verification_failed",
            expected_version=advanced_case.public._cursor(advanced_case.label).version, run_id=advanced_case.run.id))
        for subject in (advanced_case, epoch_case):
            overall = tx.put_node("Receipt", {"effect": "restart_recovery", "run": subject.run.id,
                "mission": subject.label}, {"creator": "fixture"})
            tx.put_edge(overall.id, subject.run.id, "receipt_of")
    # No current candidate/process is inspected when collecting an old result.
    with patch.object(advanced_case.public, "_pipeline_candidate_matches", side_effect=AssertionError("collection inspected worktree")), \
            patch.object(startup_reconcile, "pipeline_owner", side_effect=AssertionError("collection resumed process")):
        advanced = resumed.record_result({"exit_code": 1}, command_key="advanced")
    assert advanced.payload["binding"] == advanced_operation.bound and advanced_case.public._mission_row(advanced_case.label)["state"] == "FAILED"
    with commit_fault(ack_case.graph, committed=True):
        saved = acknowledged.record_result({"exit_code": 0}, command_key="ack-lost")
    assert acknowledged.lookup("verification.command.result", command_key="ack-lost").id == saved.id
    with commit_fault(uncertain_case.graph, committed=False):
        rejected(journal.JournalWriteInterrupted, lambda: uncertain.record_result({"exit_code": 0}, command_key="uncertain"))
    rejected(journal.JournalWriteInterrupted, lambda: uncertain.record_result({"exit_code": 0}, command_key="uncertain"))
    assert uncertain.lookup("verification.command.result", command_key="uncertain") is None
    reader = journal.VerificationObservation(reading, case.run.id, operation.operation_id)
    assert reader.lookup("verification.operation.machine").id == machine.id
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reader.record_result({"exit_code": 0}, command_key="existing"))
    rejected(ServiceError, lambda: journal.VerificationObservation(case.public, case.run.id, "wrong-operation"))
    with patch.object(case.public, "graph", unrelated):
        rejected(ServiceError, lambda: journal.VerificationObservation(case.public, case.run.id, operation.operation_id))
    before = case.graph.mutation_token()
    for payload in ({"kind": "verification.operation.intent"}, {"binding": {}}, {"collection": {}}):
        rejected(ServiceError, lambda: observer.record_result(payload, command_key="advanced"))
    rejected(ServiceError, lambda: observer.record_result({"exit_code": 0}, command_key="missing-command"))
    rejected(ServiceError, lambda: resumed.record_result({"exit_code": 0}, command_key="advanced"))
    assert resumed.record_result({"exit_code": 1}, command_key="advanced").id == advanced.id
    with case.graph.transaction():
        rejected(ServiceError, lambda: observer.record_result({"exit_code": 0}, command_key="new-epoch"))
    assert case.graph.mutation_token() == before
    assert all(case.graph.require(identity).digest == digest for identity, digest in recorded.items())
    with case.graph.transaction() as tx:
        rejected(StorageError, lambda: pipeline_restart.require_settled(tx, advanced_case.run.id))
        assert not pipeline_restart.related(tx, overall.id, "receipt_of", "in")
    complete, completed = candidate("verification-inventory-complete")
    completed.record("verification.operation.intent", intent_body)
    assert completed.claim_dispatch()[1]
    completed.record("verification.operation.machine", {"machine_id": "fixture-completed-cell"})
    journal.VerificationObservation(complete.public, complete.run.id, completed.operation_id).record_result({"status": "collected"})
    verification_cleanup(candidate, intent_body, complete, completed, reading, unrelated)
    # A wrong-bound result cannot hide an unresolved historical operation.
    with case.graph.transaction() as tx:
        journal._event_write(case.run.id, "verification.operation.result", {
            "operation_id": observer.operation_id, "command_id": None, "command_key": None,
            "binding": {**observer.bound, "head_commit": "wrong"}, "data": {"status": "untrusted"}})(tx)
    before = case.graph.mutation_token()
    events = GraphStore.iter_events
    def tiny_pages(tx, *, kind, batch_size=500):
        yield from events(tx, kind=kind, batch_size=2)
    with patch.object(GraphStore, "iter_events", tiny_pages):
        pending = journal.unresolved_verification_operations(case.public)
    identities = {(item["run_id"], item["operation_id"]) for item in pending}
    assert (advanced_case.run.id, resumed.operation_id) in identities  # The Mission is FAILED.
    assert (complete.run.id, completed.operation_id) not in identities
    assert case.graph.mutation_token() == before
    with patch.object(case.public, "graph", unrelated):
        assert journal.unresolved_verification_operations(case.public) == []
    return epoch_observer


def verification_cleanup(candidate, intent_body, complete, completed, reading, unrelated):
    """A retained result survives restart until exact Machine absence is confirmed."""
    import psycopg
    from tools.postgres_pipeline_choices_proof import refused
    graph = complete.graph
    cleanup = {"machine_id": "fixture-completed-cell", "confirmed_absent": True}
    rows = journal.unresolved_verification_operations(complete.public)
    [pending] = [row for row in rows if row["operation_id"] == completed.operation_id]
    assert pending["cleanup_only"] is True
    graph.put_node("Receipt", {"effect": "access_grant_revocation",
        "approving_answer_id": completed.bound["authority"]}, {"creator": "fixture-owner"})
    rejected(ServiceError, lambda: completed.record("verification.operation.cleanup", cleanup))
    with graph.transaction() as tx:
        overall = tx.put_node("Receipt", {"effect": "restart_recovery", "run": complete.run.id,
            "mission": complete.label}, {"creator": "fixture"})
        tx.put_edge(overall.id, complete.run.id, "receipt_of")
    # A new native service observes the committed result even after revocation.
    with mission_services(graph.database, graph.scope, reading.graph.scope.principal, graph.project,
                          complete.public.registry.host, complete.public.state_root) as (fresh, reader):
        observer = journal.VerificationObservation(fresh, complete.run.id, completed.operation_id)
        assert observer.lookup("verification.operation.result") is not None
        before = graph.mutation_token()
        for unknown in ({"machine_id": "fixture-completed-cell"},
                        {"machine_id": "fixture-completed-cell", "confirmed_absent": False},
                        {"machine_id": "unrelated-cell", "confirmed_absent": True}):
            rejected(ServiceError, lambda: observer.record_cleanup(unknown))
        assert graph.mutation_token() == before
        assert any(row["operation_id"] == completed.operation_id and row["cleanup_only"]
                   for row in journal.unresolved_verification_operations(fresh))
        with patch.object(fresh, "graph", unrelated):
            rejected(ServiceError, lambda: observer.record_cleanup(cleanup))
        stored = observer.record_cleanup(cleanup)
        assert stored.payload["binding"] == completed.bound
        assert stored.payload["collection"]["principal"] == str(graph.scope.principal)
        assert observer.record_cleanup(cleanup).id == stored.id
        reading_observer = journal.VerificationObservation(reader, complete.run.id, completed.operation_id)
        rejected(psycopg.errors.InsufficientPrivilege, lambda: reading_observer.record_cleanup(cleanup))
        assert not any(row["operation_id"] == completed.operation_id for row in journal.unresolved_verification_operations(fresh))
        with graph.transaction() as tx:
            rejected(StorageError, lambda: pipeline_restart.require_settled(tx, complete.run.id))
            assert not pipeline_restart.related(tx, overall.id, "receipt_of", "in")
    missing, operation = candidate("verification-cleanup-requires-result")
    operation.record("verification.operation.intent", intent_body)
    assert operation.claim_dispatch()[1]
    operation.record("verification.operation.machine", {"machine_id": "fixture-unfinished-cell"})
    absent = {"machine_id": "fixture-unfinished-cell", "confirmed_absent": True}
    observer = journal.VerificationObservation(missing.public, missing.run.id, operation.operation_id)
    rejected(ServiceError, lambda: operation.record("verification.operation.cleanup", absent))
    rejected(ServiceError, lambda: observer.record_cleanup(absent))
    operation.record("verification.command.intent", {"argv_digest": "cached"}, command_key="cached")
    cached, owned = operation.claim_dispatch(command_key="cached")
    assert owned
    operation.record("verification.command.result", {"exit_code": 0}, command_key="cached")
    operation.record("verification.operation.result", {"status": "collected"})
    operation.record("verification.command.intent", {"argv_digest": "new"}, command_key="new")
    refused(ServiceError, "verification.operation_terminal", lambda: operation.claim_dispatch(command_key="new"))
    assert operation.claim_dispatch(command_key="cached") == (cached, False)
    stored = operation.record("verification.operation.cleanup", absent)
    assert observer.record_cleanup(absent).id == stored.id
    refused(ServiceError, "verification.operation_terminal", lambda: operation.claim_dispatch(command_key="new"))
    assert operation.claim_dispatch(command_key="cached") == (cached, False)
    no_machine, operation = candidate("verification-cleanup-requires-machine")
    operation.record("verification.operation.intent", intent_body)
    assert operation.claim_dispatch()[1]
    operation.record("verification.operation.result", {"status": "collected"})
    observer = journal.VerificationObservation(no_machine.public, no_machine.run.id, operation.operation_id)
    rejected(ServiceError, lambda: operation.record("verification.operation.cleanup", absent))
    rejected(ServiceError, lambda: observer.record_cleanup(absent))


def redelivery_operations(service, reading, catalog, commit_fault):
    """Real PG and Git retain one prospective commit across missing scratch; the cell is a stub."""
    import psycopg
    from agentos import policy
    from tests.test_mechanical_test_redelivery import MechanicalTestRedelivery, TEST_PATH, git
    from tools.postgres_pipeline_choices_proof import approve_fixture, refused
    from agentos.manifest import generate_manifest
    from agentos.ids import content_digest
    from dataclasses import replace
    from agentos.storage.project_graph import ProjectGraph
    fixture = MechanicalTestRedelivery()
    with patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(service.state_root)}):
        fixture.setUp()
    try:
        fixture.branches()
        graph = service.graph
        catalog.bind_checkout(graph.scope.workspace, service.registry.host, str(fixture.repo), graph.project)
        body = {"goal": "Retain prospective verification", "engine": "codex", "network": False,
                "repository": {"root": str(fixture.repo), "slug": fixture.record.repository, "base_commit": fixture.base},
                "writable_paths": [TEST_PATH], "verification_commands": [["python3", "-c", "pass"]]}
        def run_fixture(label):
            approve_fixture(graph, label, {**body, "goal": label})
            with graph.transaction() as tx:
                run = tx.put_node("Run", {"allocation": fixture.allocation.to_dict(), "run_dir": str(fixture.root / label)},
                                  {"creator": "fixture", "mission": label})
                tx.put_edge(label, run.id, "executed_as")
                for state, trigger in (("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                                       ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered")):
                    tx.apply_workflow(ObservedEvent(mission_id=label, to_state=state, trigger=trigger,
                        expected_version=service._cursor(label).version, run_id=run.id))
                manifest = generate_manifest(fixture.worktree, fixture.base, fixture.candidate)
                review = tx.put_node("Review", {"approve": True, "head_commit": fixture.candidate,
                    "manifest_digest": manifest.digest}, {"creator": "fixture"})
                tx.put_edge(run.id, review.id, "reviewed_by")
            return graph.require(label), run

        inputs = fixture.remote.resolve_merge_inputs(fixture.record)
        def factory(run, target=service, observed=None):
            return journal.RedeliveryVerification(target, run.id, fixture.record, observed or inputs,
                fixture.manager, lambda: fixture.remote.resolve_merge_inputs(fixture.record))

        policy_bool = policy.get_bool
        with patch("agentos.merge_grant.policy_mod.get_bool", side_effect=lambda key: True if key == "github.automerge" else policy_bool(key)), \
                patch.object(service, "_worktree_manager", return_value=fixture.manager):
            service.merge_grants.set(active=True, scope="disposable redelivery", granted_by="fixture-owner", repos=[fixture.record.repository])
            _, reserved_run = run_fixture("redelivery-one-reservation")
            def reserve(_):
                try:
                    return factory(reserved_run).reserve()[0]
                except ServiceError as exc:
                    assert exc.code == "verification.redelivery_preparation_unknown"
                    return False
            with ThreadPoolExecutor(max_workers=3) as pool:
                assert sum(pool.map(reserve, range(3))) == 1
            assert len(graph.produced_events(reserved_run.id, kind=journal.REDELIVERY_RESERVED)) == 1
            rejected(ServiceError, lambda: factory(reserved_run).reserve())
            rejected(psycopg.errors.InsufficientPrivilege, lambda: factory(reserved_run, reading).reserve())
            for committed in (True, False):
                _, uncertain_run = run_fixture(f"redelivery-reservation-commit-{committed}")
                uncertain = factory(uncertain_run)
                with commit_fault(graph, committed=committed):
                    rejected(ServiceError, uncertain.reserve)
                rejected(ServiceError, uncertain.reserve)
                assert not uncertain.worktree.exists()

            mission, run = run_fixture("redelivery-retained-candidate")
            state = {"interrupted": True, "owners": [], "commands": {}, "operations": []}
            def cell(**kwargs):
                operation = kwargs["operation_factory"]()
                state["operations"].append(operation)
                operation.record("verification.operation.intent", {"image": "disposable-cell", "expected_duration_seconds": 60})
                _, owned = operation.claim_dispatch()
                state["owners"].append(owned)
                if owned:
                    operation.record("verification.operation.machine", {"machine_id": "fixture-redelivery-cell"})
                result = fixture.make_cell(**kwargs)
                original = result.run
                def execute(**request):
                    command_key = content_digest(list(request["argv"]))
                    operation.record("verification.command.intent", {"argv_digest": command_key}, command_key=command_key)
                    _, command_owned = operation.claim_dispatch(command_key=command_key)
                    state["commands"].setdefault(command_key, []).append(command_owned)
                    if state["interrupted"]:
                        raise RuntimeError("disposable interrupted cell response")
                    observed = original(**request)
                    journal.VerificationObservation(service, run.id, operation.operation_id).record_result(
                        {"exit_code": 0, "evidence_ref": "disposable authenticated fixture"}, command_key=command_key)
                    return observed
                result.run = execute
                def close(*, completed=False):
                    if completed and not state["interrupted"]:
                        observer = journal.VerificationObservation(service, run.id, operation.operation_id)
                        observer.record_result({"status": "collected"})
                        # The stub owns no real cell; absence is its confirmed state.
                        observer.record_cleanup({"machine_id": "fixture-redelivery-cell", "confirmed_absent": True})
                result.close = close
                return result
            fixture.cell_factory.side_effect = cell
            def gate():
                return service._redelivery_conflict_gate(mission, run, fixture.record, fixture.remote, inputs)
            assert service._attempt_baselines_conflict_resolution_locked(
                mission.id, run, None, fixture.record, fixture.remote, {"mergeable": "CONFLICTING"}) is None
            [interruption] = graph.produced_events(run.id, kind="delivery.baselines_conflict_resolution")
            assert interruption.payload["verification_interrupted"] is True
            assert not journal.redelivery_retry_blocked(graph, run.id, fixture.record.head_commit)
            first = state["operations"][0]
            retained = first.factory
            head = retained.prepared.payload["head_commit"]
            manifest = retained.prepared.payload["manifest"]
            assert retained.worktree.is_dir() and git(fixture.repo, "rev-parse", retained.ref) == head
            assert any(row["operation_id"] == first.operation_id for row in journal.unresolved_verification_operations(service))
            # Delete only this fixture's owned scratch, retaining the exact Git ref.
            git(fixture.repo, "worktree", "remove", "--force", str(retained.worktree))
            state["interrupted"] = False
            original_git, commits = fixture.manager._git, []
            def observed_git(cwd, *args):
                if "commit" in args or "merge" in args:
                    commits.append(args)
                return original_git(cwd, *args)
            with patch.object(fixture.manager, "_git", observed_git):
                proof = gate()
            assert proof["disposition"] == "green" and proof["prospective"] == head and not commits
            assert state["owners"] == [True, False] and all(sum(owners) == 1 for owners in state["commands"].values())
            assert state["operations"][-1].bound["manifest_digest"] == first.bound["manifest_digest"]
            assert state["operations"][-1].factory.prepared.payload["manifest"] == manifest
            assert not retained.worktree.exists() and git(fixture.repo, "rev-parse", retained.ref) == head
            assert not any(row["operation_id"] == first.operation_id for row in journal.unresolved_verification_operations(service))
            assert service._mission_row(mission.id)["state"] == "DRAFT_READY"
            assert not fixture.remote.pushes
            # A different canonical base cannot obtain another slot for this reviewed head.
            changed_inputs = {**inputs, "base": fixture.base}
            changed = factory(run, observed=changed_inputs)
            changed.observe_inputs = lambda: changed_inputs
            rejected(ServiceError, changed.reserve)
            changed_record = replace(fixture.record, head_commit=fixture.main)
            changed = journal.RedeliveryVerification(service, run.id, changed_record,
                {"base": fixture.main, "candidate": fixture.main}, fixture.manager,
                lambda: {"base": fixture.main, "candidate": fixture.main})
            rejected(ServiceError, changed.reserve)
            assert len(graph.produced_events(run.id, kind=journal.REDELIVERY_RESERVED)) == 1
            git(fixture.repo, "update-ref", retained.ref, fixture.candidate, head)
            calls = len(state["operations"])
            assert gate()["disposition"] == "textual_conflicts" and len(state["operations"]) == calls
            git(fixture.repo, "update-ref", retained.ref, head, fixture.candidate)
            with patch.object(service.registry, "epoch", service.registry.epoch + 1):
                rejected(StorageError, lambda: factory(run).reserve())
            other = catalog.project(graph.scope.workspace, "redelivery unrelated project")
            catalog.membership(graph.scope.workspace, other, graph.scope.principal, "owner")
            with patch.object(service, "graph", ProjectGraph(graph.database, graph.scope, other)):
                rejected(ServiceError, lambda: factory(run).reserve())
            # A second, altered prospective publication cannot replace the pinned one.
            forged = {k: v for k, v in retained.prepared.payload.items() if k not in {"kind", "at"}}
            forged = {**forged, "manifest_digest": "sha256:" + "f" * 64}
            with graph.transaction() as tx:
                journal._event_write(run.id, journal.REDELIVERY_PREPARED, forged)(tx)
            rejected(ServiceError, lambda: factory(run).reserve())
            grant = service.merge_grants.current()
            service.merge_grants.set(active=False, scope="disposable revocation", granted_by="fixture-owner", repos=grant["repos"])
            refused(ServiceError, "verification.redelivery_authority_changed", lambda: factory(run).reserve())
            service.merge_grants.set(active=True, scope="different disposable grant", granted_by="fixture-owner", repos=grant["repos"])
            refused(ServiceError, "verification.redelivery_binding_changed", lambda: factory(run).reserve())
            graph.put_node("Receipt", {"effect": "access_grant_revocation",
                "approving_answer_id": first.bound["authority"]}, {"creator": "fixture-owner"})
            refused(ServiceError, "verification.redelivery_authority_changed", lambda: factory(run).reserve())
            observer = journal.VerificationObservation(service, run.id, first.operation_id)
            assert observer.lookup("verification.operation.result") is not None
            with graph.transaction() as tx:
                claim = tx.put_node("Receipt", {"effect": "restart_recovery", "run": run.id,
                    "mission": mission.id}, {"creator": "fixture"})
                tx.put_edge(claim.id, run.id, "receipt_of")
            observer.record_result({"status": "collected"})
            with graph.transaction() as tx:
                rejected(StorageError, lambda: pipeline_restart.require_settled(tx, run.id))
    finally:
        fixture.doCleanups()


def beat_gap_correlation(service):
    """A pipeline that began after the stopped worker's last beat is still that worker's.

    The beat lists live pipelines once per tick and a stopped worker writes
    no final beat, so the release of 2026-10-28 02:57:33 found a verification
    that began at 02:57:29 unlisted and parked it on an owner card.
    """
    from agentos.storage.pipeline_choices import REQUESTED
    from agentos.storage.worker_projects import entered_since
    saved = service.worker_started_at, service.previous_worker_heartbeat
    row = create(service, "pipeline-beat-gap")
    label, graph = row["mission_id"], service.graph
    with graph.database.read_snapshot(graph.scope) as conn:
        since = conn.execute("SELECT " + entered_since("m.state") + " AS since FROM missions m "
            "WHERE m.workspace_id=%s AND m.project_id=%s AND m.id=%s",
            (graph.scope.workspace, graph.project, label)).fetchone()["since"]
    entered = datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp()

    def correlates(beat, started, listed=()):
        service.worker_started_at = started
        service.previous_worker_heartbeat = {"at": beat, "worker_started_at": beat - 60,
                                             "verifying_reviewing": list(listed)}
        return service._restart_correlates(mission_id=label, failure_at=started, require_prior_pipeline=True)

    time.sleep(max(0.0, entered + 1.0 - time.time()))
    now = time.time()  # the restart window ends at the real clock
    assert correlates(entered - 5, now), "began five seconds after the last beat: resumed once"
    assert correlates(entered + 0.5, now, [label]), "a listed pipeline still correlates"
    with patch.object(pipeline_restart, "BEAT_SLACK_SECONDS", 0.0):
        assert not correlates(entered + 0.5, now), "the beat would have listed it: the owner card"
    assert not correlates(entered - 10, entered - 1), "began after this worker started: this worker's own"
    service._set_blocked(label, REQUESTED)
    assert not correlates(entered - 5, now), "parked for its owner: never resumed by a restart"
    with graph.transaction() as tx:
        tx.apply_workflow(ObservedEvent(mission_id=label, to_state="FAILED", trigger="verification_failed",
            expected_version=service._cursor(label).version, run_id=row["run_id"]))
    service.worker_started_at, service.previous_worker_heartbeat = saved


def changed_after_claim(service):
    graph = service.graph
    row = create(service, "pipeline-after-claim-race")
    original = MissionService.retry_pipeline
    calls = []
    def retry(bound, mission_id, **kwargs):
        calls.append(mission_id)
        assert kwargs["_expected_row"] == row
        with graph.transaction() as tx:
            tx.apply_workflow(ObservedEvent(mission_id=mission_id, to_state="FAILED", trigger="verification_failed",
                expected_version=row["workflow_version"], run_id=row["run_id"]))
        return original(bound, mission_id, **kwargs)
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), \
            patch.object(MissionService, "retry_pipeline", retry), \
            patch.object(MissionService, "_recovery_unpark_gate", side_effect=AssertionError("changed workflow entered retry")):
        results = service.reconcile()
    assert calls == [row["mission_id"]]
    assert any(item.get("reason") == "storage.pipeline_restart_workflow_changed" for item in results)
    row = create(service, "pipeline-after-claim-candidate")
    with patch.object(MissionService, "_pipeline_candidate_matches", side_effect=[True, False]), \
            patch.object(MissionService, "_verify_and_review", side_effect=AssertionError("changed candidate entered pipeline")):
        results = service.reconcile()
    assert any(item.get("reason") == "storage.pipeline_restart_candidate_changed" for item in results)


if __name__ == "__main__":
    proof_cli(prove, __doc__)
