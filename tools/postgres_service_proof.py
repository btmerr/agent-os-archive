#!/usr/bin/env python3
"""Construct the real mission service on a disposable PostgreSQL database."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.service import MissionService, ServiceError
from agentos import queue_history
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowError
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli, restored_native_fixture
from agentos.storage.blobs import BlobStore
from tools.postgres_planning_checks import exercise_planning, exercise_attempt
from tools.postgres_worker_checks import exercise_worker
from tools.postgres_approval_checks import exercise_approval
from tools.postgres_page_checks import exercise_pages
from tools.postgres_cooccurrence_checks import exercise_cooccurrence
from tools.postgres_dispatch_checks import exercise_dispatch
from tools.postgres_run_observation_checks import exercise_run_observations
from tools.postgres_executor_ledger_checks import exercise_executor_ledger
from tools.postgres_success_checks import exercise_success
from tools.postgres_supervision_checks import exercise_supervision
from tools.postgres_candidate_checks import exercise_candidate
from tools.postgres_choices_audit_checks import exercise_choices_audit
from tools.postgres_artifact_checks import exercise_artifacts
from tools.postgres_blocker_checks import exercise_blockers
from tools.postgres_reroute_checks import exercise_reroute
from tools.postgres_groom_checks import exercise_groom


def exercise_queue(service, reading):
    import psycopg

    graph = service.graph
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(lambda _: service._enter_queue("service-mission", {}, notify=False), range(2)))
    first = graph.queue_entry("service-mission")
    assert first["interval"] == 1 and first["entered_at"]
    service._enter_queue("service-mission", {}, notify=False)
    assert graph.queue_entry("service-mission") == first
    assert len(graph.produced_events("service-mission", kind="queue.entered")) == 1
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading._enter_queue("service-mission", {}, notify=False))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading._leave_queue("service-mission"))
    with patch("agentos.storage.queue.append", side_effect=RuntimeError("queue journal unavailable")):
        rejected(RuntimeError, lambda: service._leave_queue("service-mission"))
    assert graph.queue_entry("service-mission") == first
    service._leave_queue("service-mission")
    service._leave_queue("service-mission")
    assert len(graph.produced_events("service-mission", kind="queue.left")) == 1
    with patch("agentos.storage.queue.append", side_effect=RuntimeError("entry journal unavailable")):
        rejected(RuntimeError, lambda: service._enter_queue("service-mission", {}, notify=False))
    assert graph.queue_entry("service-mission")["entered_at"] is None
    assert graph.queue_entry("service-mission")["interval"] == 1
    service._enter_queue("service-mission", {}, notify=False)
    assert graph.queue_entry("service-mission")["interval"] == 2
    rejected(ValueError, lambda: queue_history.enter(graph, "service-mission", "2026-09-09T00:00:00"))


def exercise(admin, database, scope, reader, project, private, root):
    import psycopg

    graph = ProjectGraph(database, scope, project)
    host = IdentityAdmin(admin).host(scope.workspace, "disposable service")
    persistence = PostgresServicePersistence(graph, host=host, notification_channels=[])
    service = MissionService(graph, state_root=root, oracle_transports={}, engines={}, persistence=persistence)
    other = ProjectGraph(database, scope, private)
    rejected(ServiceError, lambda: MissionService(other, state_root=root, oracle_transports={}, engines={},
                                                persistence=persistence))
    store = WorkflowStore(database)
    store.create(scope, project, mission_id="service-mission", goal="Native service proof", key="create")
    cursor = service._cursor("service-mission")
    stale = service._cursor("service-mission")
    result = service._command("service-mission", "APPROVED", trigger="approve", cursor=cursor, actor="fixture-operator")
    assert result.version == cursor.version == 1 and result.state == cursor.state == "APPROVED"
    assert service._mission_row("service-mission")["workflow_version"] == 1
    assert service.mission_status("service-mission")["state"] == "APPROVED"
    assert service.reducer.current("service-mission") == ("APPROVED", 1)
    payload = graph.require(result.event_id).payload
    assert payload["at"] == result.at and payload["actor"] == "fixture-operator"
    assert graph.require(result.event_id).provenance["creator"] == str(scope.principal)
    rejected(WorkflowError, lambda: service._command("service-mission", "APPROVED", trigger="approve", cursor=stale))
    reading = ProjectGraph(database, Scope(scope.workspace, reader), project)
    read_service = MissionService(reading, state_root=root, oracle_transports={}, engines={},
        persistence=PostgresServicePersistence(reading, host=host, notification_channels=[]))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: read_service._observe(
        "service-mission", "APPROVED", trigger="admission"))
    with patch("agentos.storage.workflow.append", side_effect=RuntimeError("journal unavailable")):
        rejected(RuntimeError, lambda: service._observe("service-mission", "APPROVED", trigger="admission", cursor=cursor))
    assert cursor.version == 1 and service._cursor("service-mission").version == 1
    assert len(graph.produced_events("service-mission", kind="workflow.transition")) == 1
    foreign_run = other.put_node("Run", {}, {"creator": "fixture"})
    wrong_type = graph.put_node("Event", {}, {"creator": "fixture"})
    for identity in ("absent-run", foreign_run.id, wrong_type.id):
        rejected(StorageError, lambda: service._observe("service-mission", "RUNNING", trigger="launch",
                                                       cursor=cursor, run_id=identity))
    assert cursor.version == 1 and service._cursor("service-mission").version == 1
    assert service.registry.active() == [] and service.drive_workflow_effects() == []
    reservation, created = service._reserve_mission_launch("service-mission", 1)
    repeated, duplicate = service._reserve_mission_launch("service-mission", 1)
    assert created and not duplicate and reservation == repeated
    rejected(ServiceError, lambda: service._claim_launch_slot(mission_id="service-mission",
        engine_id="codex", execution_host="local", engine_cap=1, repository={}, payload={}))
    assessment = service._admission_assessment("service-mission", {"engine": "codex"}, "codex")
    repeated_assessment = service._admission_assessment("service-mission", {"engine": "codex"}, "codex")
    assert assessment.blocker and assessment.fingerprint == repeated_assessment.fingerprint
    assert len([node for node in graph.nodes_of_type("Evidence") if node.payload.get("kind") == "admission.assessment"]) == 1
    exercise_queue(service, read_service)
    store.create(scope, project, mission_id="unapproved-queue", goal="must not queue", key="unapproved")
    rejected(StorageError, lambda: service._enter_queue("unapproved-queue", {}, notify=False))
    assert graph.queue_entry("unapproved-queue") is None
    exercise_planning(service, read_service, other)
    exercise_attempt(service, read_service, root)
    exercise_worker(service, root)
    approved_payload = exercise_approval(service, read_service, root, admin=admin)
    exercise_pages(service, read_service, other)
    exercise_cooccurrence(admin, database, scope, reader)
    exercise_dispatch(admin, database, scope, reader, host, root, approved_payload)
    exercise_run_observations(admin, database, scope, reader, host, root, approved_payload)
    exercise_executor_ledger(service, read_service, other)
    exercise_success(service, root, approved_payload)
    exercise_supervision(admin, database, scope, reader, host, root, approved_payload)
    exercise_candidate(service, root, approved_payload)
    exercise_choices_audit(service, read_service, other)
    exercise_reroute(service, read_service, other, approved_payload)
    exercise_artifacts(admin, service, read_service, other, root)
    exercise_blockers(admin, service, read_service, other, root)
    exercise_groom(admin, service, read_service, other)
    # No SQLite authority may reappear. The report snapshot cache (7d0b87d4)
    # is derived, rebuildable report input, never graph authority, and is not
    # part of the recovery checkpoint; only that directory is exempt.
    from agentos.storage.report_snapshot import CACHE_DIRECTORY
    sqlite_files = [path for path in list(root.rglob("*.db")) + list(root.rglob("*.sqlite*"))
                    if CACHE_DIRECTORY not in path.relative_to(root).parts]
    assert not sqlite_files, [str(path.relative_to(root)) for path in sqlite_files]
    assert service.notifier.close() == read_service.notifier.close() == []
    return {"real_service_constructed_on_postgres": True, "service_commands_use_native_authority": True,
            "native_terminal_observations_are_atomic_scoped_and_deduplicated": True,
            "native_executor_ledgers_preserve_atomicity_binding_and_legacy_attachment": True,
            "native_no_change_success_requires_actual_verification": True,
            "native_fixture_supervision_completion_and_authorized_cancellation": True,
            "native_public_startup_reconnects_and_completes_real_fixture_supervisors": True,
            "native_restart_resumes_manifest_bound_candidate_with_scripted_review": True,
            "native_failed_pipeline_reentry_reaches_local_delivery": True,
            "native_owner_pipeline_choice_resumes_verified_candidate_once": True,
            "read_only_and_restored_workers_cannot_signal_native_processes": True,
            "local_fixture_processes_started": True,
            "native_changed_candidate_reaches_local_delivery_after_scripted_review": True,
            "native_choices_audits_are_scoped_atomic_and_bound_to_exact_candidate": True,
            "native_review_capture_preserves_redaction_scope_and_restorable_bodies": True,
            "native_off_track_and_idle_advisories_preserve_running_authority": True,
            "native_engine_reroute_preserves_answer_and_fresh_successor_approval": True,
            "public_native_failed_poll_records_usage_without_rewinding_cancellation": True,
            "native_cooccurrence_preserves_scope_caps_rollback_and_asserted_authority": True,
            "native_dispatch_queue_is_scoped_and_failures_do_not_strand_later_candidates": True,
            "native_service_counters_are_atomic_immutable_and_reader_visible": True,
            "native_queue_groom_heartbeat_and_changed_receipts_are_atomic": True,
            "native_admission_preview_uses_existing_policy_without_granting_launch": True,
            "public_mission_status_uses_native_state": True,
            "run_binding_requires_same_project_run": True,
            "unported_admission_cannot_issue_compatibility_grants": True,
            "service_reservation_keeps_one_durable_run_identity": True,
            "service_admission_assessment_records_deduplicated_native_evidence": True,
            "service_queue_intervals_are_atomic_and_idempotent": True,
            "actual_planner_results_adopted_atomically": True,
            "stale_planning_results_cannot_rewind_conversation_or_workflow": True,
            "concurrent_adoption_is_idempotent_and_bad_navigation_rolls_back": True,
            "scripted_planner_start_reply_and_job_recovery_use_native_reads": True,
            "public_new_idea_and_reply_use_native_engine_and_recovery_evidence": True,
            "memory_firewall_and_repository_filters_preserved": True,
            "concurrent_planning_schema_failures_keep_exact_streak": True,
            "expired_planning_attempt_cannot_commit_graph_or_service_writes": True,
            "native_planner_retry_budget_follows_live_attempt_and_survives_retry": True,
            "planning_worker_renews_and_preserves_transcript_snapshots": True,
            "public_approval_commits_answer_and_workflow_atomically": True,
            "approval_digest_base_preflight_scope_and_concurrency_denials_preserved": True,
            "approved_native_mission_has_read_only_capacity_and_placement_assessment": True,
            "owner_and_reader_mission_views_do_not_write_admission_evidence": True,
            "native_mission_pages_preserve_scope_keyset_bounds_and_closure_evidence": True,
            "execution_page_retries_changed_commits_and_refuses_continuing_churn": True,
            "concurrent_workers_dispatch_once_and_ambiguous_failures_require_reconciliation": True,
            "stale_and_read_only_commands_refused": True, "failed_transition_does_not_advance_cursor": True,
            "no_sqlite_created": True, "production_connected": False, "providers_invoked": False}


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-native-service-") as directory, native_fixture(binaries) as (dsn, admin):
        scope, reader, project, private = scoped_identity(admin, "native service")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            result = exercise(admin, database, scope, reader, project, private, Path(directory))
        finally:
            database.close()
        blobs = BlobStore(Path(directory) / "bodies")
        references = [{"sha256": path.name, "bytes": path.stat().st_size} for path in blobs.root.iterdir()]
        with restored_native_fixture(binaries, admin, scope.workspace, Path(directory), blobs, references):
            result["service_history_survives_cold_restore"] = True
        return result


if __name__ == "__main__":
    proof_cli(prove, __doc__)
