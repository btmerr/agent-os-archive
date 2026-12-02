#!/usr/bin/env python3
"""Exercise native PostgreSQL invariants on a fresh private cluster only."""

import argparse
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.postgres_rehearsal import disposable_postgres
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.effects import EffectStore
from agentos.storage.identity import IdentityAdmin
from agentos.storage import journal, projections
from agentos.storage import graph as pg_graph
from agentos.storage.schema import install
from agentos.storage.workflow import WorkflowStore
from agentos.storage.jobs import JobStore
from agentos.storage.blobs import BlobStore
from agentos.storage.queue import QueueStore, comparison as queue_comparison
from agentos.workflow import ObservedEvent, WorkflowCommand, WorkflowError


def rejected(kind, work):
    try:
        work()
    except kind:
        return
    raise AssertionError(f"expected rejection: {kind}")


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with disposable_postgres(binaries) as dsn, psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute("CREATE ROLE aos_runtime LOGIN NOSUPERUSER NOBYPASSRLS")
        install(admin, runtime_role="aos_runtime")
        install(admin, runtime_role="aos_runtime")
        rejected(ValueError, lambda: install(admin, runtime_role=admin.info.user))
        identity = IdentityAdmin(admin)
        workspace = identity.workspace("proof")
        person = identity.person(workspace, "same person, two verified subjects")
        first = identity.principal(workspace, person, provider="device", subject="first")
        second = identity.principal(workspace, person, provider="browser", subject="second")
        project = identity.project(workspace, "shared")
        private = identity.project(workspace, "restricted")
        identity.membership(workspace, project, first, "owner")
        identity.membership(workspace, private, second, "writer")
        host = identity.host(workspace, "fixture-host")
        identity.bind_checkout(workspace, host, "/old/path", project)
        identity.bind_checkout(workspace, host, "/new/path", project)
        rejected(psycopg.errors.UniqueViolation,
                 lambda: identity.bind_checkout(workspace, host, "/old/path", private))
        runtime_dsn = make_conninfo(dsn, user="aos_runtime")
        database = Database(runtime_dsn, max_connections=4)
        try:
            checks = exercise(admin, database, identity, Scope(workspace, first),
                              Scope(workspace, second), project, private)
        finally:
            database.close()
        return {"postgres_version": admin.info.server_version, "checks": checks,
                "passed": len(checks), "production_connected": False,
                "service_integration_complete": False}


def exercise(admin, database, identity, scope, other, project, private):
    import psycopg

    checks, workflow, effects = [], WorkflowStore(database), EffectStore(database)
    assert database.resolve_verified_identity(scope.workspace, provider="device", subject="first") == scope
    rejected(StorageError, lambda: database.resolve_verified_identity(scope.workspace, provider="device", subject="first@example.com"))
    rejected(StorageError, lambda: database.resolve_verified_identity(scope.workspace, provider="browser", subject="first"))
    checks.append("verified_identity_uses_exact_provider_subject_binding")
    original = workflow.create(scope, project, mission_id="first", goal="test", key="same-key")
    assert workflow.create(scope, project, mission_id="first", goal="test", key="same-key") == original
    workflow.create(other, private, mission_id="secret", goal="private", key="same-key")
    rejected(StorageError, lambda: workflow.create(scope, project, mission_id="different", goal="test", key="same-key"))
    checks.append("idempotency_is_principal_scoped_and_content_bound")

    with database.transaction(scope) as conn:
        assert "secret" not in {row["id"] for row in conn.execute("SELECT id FROM missions")}
        assert private not in {row["id"] for row in conn.execute("SELECT id FROM projects")}
    rejected(psycopg.errors.InsufficientPrivilege,
             lambda: workflow.get(scope, private, "secret"))
    rejected(psycopg.errors.InsufficientPrivilege,
             lambda: workflow.get(Scope(uuid4(), scope.principal), project, "first"))
    checks.append("row_security_hides_unassigned_projects_and_workspaces")

    with database.pool.connection() as conn:
        assert not conn.execute("SELECT current_setting('agentos.principal_id',true) AS value").fetchone()["value"]
        assert conn.execute("SELECT count(*) AS n FROM missions").fetchone()["n"] == 0
    checks.append("pooled_connection_does_not_retain_scope")

    approval = WorkflowCommand("first", "APPROVED", "approve", expected_version=0)
    approved = workflow.apply(scope, project, approval, key="approval")
    assert workflow.apply(scope, project, approval, key="approval") == approved
    rejected(WorkflowError, lambda: workflow.apply(scope, project, approval, key="stale"))
    workflow.apply(scope, project, ObservedEvent("first", "RUNNING", "launch", expected_version=1), key="launch")
    failure = ObservedEvent("first", "FAILED", "provider_failed", expected_version=2, blocked="fixture")
    with patch("agentos.storage.workflow.effect_intents", return_value=("notify_terminal", None)):
        rejected(psycopg.errors.NotNullViolation, lambda: workflow.apply(scope, project, failure, key="fail"))
    assert workflow.get(scope, project, "first")["state"] == "RUNNING"
    with database.transaction(scope) as conn:
        assert conn.execute("SELECT count(*) AS n FROM effects").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM commands WHERE key='fail'").fetchone()["n"] == 0
    workflow.apply(scope, project, failure, key="fail")
    checks.append("workflow_journal_result_and_effects_commit_or_rollback_together")

    workflow.create(scope, project, mission_id="queue-proof", goal="queue", key="queue-create")
    queue = QueueStore(database)
    rejected(StorageError, lambda: queue.enter(scope, project, "queue-proof", key="early", expected_version=-1, expected_mission_version=0))
    workflow.apply(scope, project, WorkflowCommand("queue-proof", "APPROVED", "approve", expected_version=0), key="queue-approve")
    request = {"key": "queue-enter", "expected_version": -1, "expected_mission_version": 1}
    with patch("agentos.storage.queue.append", side_effect=RuntimeError("queue write interrupted")):
        rejected(RuntimeError, lambda: queue.enter(scope, project, "queue-proof", **request))
    assert queue.get(scope, project, "queue-proof") is None
    with database.transaction(scope) as conn:
        assert conn.execute("SELECT count(*) AS n FROM commands WHERE key='queue-enter'").fetchone()["n"] == 0
    first_entry = queue.enter(scope, project, "queue-proof", **request)
    assert queue.enter(scope, project, "queue-proof", **request) == first_entry
    rejected(StorageError, lambda: queue.leave(scope, project, "queue-proof", key="stale-leave", expected_version=-1))
    queue.leave(scope, project, "queue-proof", key="leave", expected_version=0)
    assert queue.enter(scope, project, "queue-proof", **request) == first_entry
    assert queue.get(scope, project, "queue-proof")["entered_at"] is None
    again = queue.enter(scope, project, "queue-proof", key="queue-again", expected_version=1, expected_mission_version=1)
    assert again["interval"] == 2 and again["version"] == 2
    with admin.transaction():
        admin.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        assert queue_comparison(admin, scope.workspace)["equal"]
    with admin.transaction():
        admin.execute("UPDATE agentos.queue_entries SET interval=interval+1 WHERE mission_id='queue-proof'")
        assert not queue_comparison(admin, scope.workspace)["equal"]
        raise psycopg.Rollback()
    checks.append("queue_versions_and_response_retries_preserve_exact_wait_intervals")

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(lambda i: workflow.create(scope, project, mission_id=f"parallel-{i}",
                                                            goal="parallel", key=f"parallel-{i}"), range(12)))
    assert len({row["source_position"] for row in results}) == 12
    checks.append("concurrent_commands_have_distinct_commit_ordered_positions")

    with ThreadPoolExecutor(max_workers=1) as workers:
        try:
            with database.transaction(scope) as conn:
                provisional = journal.append(conn, scope, project, stream="probe", version=0, kind="probe", payload={})
                pending = workers.submit(workflow.create, scope, project, mission_id="after-rollback", goal="test", key="after-rollback")
                rejected(TimeoutError, lambda: pending.result(timeout=.1))
                raise RuntimeError("rollback-first-writer")
        except RuntimeError as exc:
            assert str(exc) == "rollback-first-writer"
        assert pending.result(timeout=5)["source_position"] == provisional + 1
        assert admin.execute("SELECT position FROM agentos.journal WHERE stream='node:after-rollback'").fetchone()[0] == provisional
    checks.append("uncommitted_position_cannot_be_overtaken_and_rollback_leaves_no_gap")

    generation = projections.start(admin, scope.workspace)
    while projections.catch_up(admin, scope.workspace, generation, batch_size=3)["applied"]:
        pass
    projections.activate(admin, scope.workspace, generation)
    before = projections.portfolio(database, scope, project=project, limit=3)
    assert before["available"] and not before["stale"] and len(before["items"]) == 3
    assert before["next_after"] is not None
    assert all(row["project_id"] == str(project) for row in before["counts"])
    shadow = projections.start(admin, scope.workspace)
    projections.catch_up(admin, scope.workspace, shadow, batch_size=1)
    rejected(StorageError, lambda: projections.activate(admin, scope.workspace, shadow))
    assert projections.portfolio(database, scope)["generation"] == str(generation)
    workflow.create(scope, project, mission_id="during-rebuild", goal="test", key="during-rebuild")
    assert projections.portfolio(database, scope)["stale"]
    while projections.catch_up(admin, scope.workspace, shadow)["applied"]:
        pass
    projections.activate(admin, scope.workspace, shadow)
    assert projections.catch_up(admin, scope.workspace, shadow)["applied"] == 0
    assert not projections.portfolio(database, scope)["stale"]
    with database.transaction(scope) as conn:
        assert {row["state"] for row in conn.execute("SELECT state FROM effects")} == {"pending"}
    checks.append("online_shadow_rebuild_catches_up_and_never_claims_effects")

    broken = projections.start(admin, scope.workspace)
    from agentos.storage.journal import verified_envelope
    calls = 0
    def crash_before_checkpoint(*args):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("injected-projector-crash")
        return verified_envelope(*args)
    with patch("agentos.storage.projections.verified_envelope", side_effect=crash_before_checkpoint):
        rejected(RuntimeError, lambda: projections.catch_up(admin, scope.workspace, broken))
    assert admin.execute("SELECT position,error FROM agentos.projection_generations WHERE id=%s",
                         (broken,)).fetchone() == (0, "projection_batch_failed")
    assert admin.execute("SELECT count(*) FROM agentos.mission_views WHERE generation_id=%s", (broken,)).fetchone()[0] == 0
    projections.catch_up(admin, scope.workspace, broken)
    assert admin.execute("SELECT error FROM agentos.projection_generations WHERE id=%s", (broken,)).fetchone()[0] is None
    assert not projections.portfolio(database, scope, min_position=10**9)["satisfies_min_position"]
    checks.append("projector_crash_rolls_back_rows_and_checkpoint_then_recovers")

    claimed = effects.claim(scope, project)
    assert claimed is not None
    rejected(StorageError, lambda: effects.delivered(scope, project, claimed["id"], uuid4(), "receipt", {"ok": True}))
    effects.delivered(scope, project, claimed["id"], claimed["claim_token"], "receipt", {"ok": True})
    effects.delivered(scope, project, claimed["id"], claimed["claim_token"], "receipt", {"ok": True})
    rejected(StorageError, lambda: effects.delivered(scope, project, claimed["id"], claimed["claim_token"], "receipt", {"changed": True}))
    expired = effects.claim(scope, project, lease_seconds=1)
    assert expired is not None
    from tests.support import wait_until
    assert wait_until(lambda: expired['id'] in {row['id'] for row in effects.unresolved(scope, project)}, timeout=5)
    rejected(StorageError, lambda: effects.delivered(scope, project, expired["id"], expired["claim_token"], "late", {"ok": True}))
    effects.claim(scope, project)
    assert expired["id"] in {row["id"] for row in effects.unresolved(scope, project)}
    checks.append("stale_claims_are_fenced_and_expired_effects_are_not_replayed")

    with TemporaryDirectory(prefix="aos-artifacts-proof-") as directory:
        checks.extend(exercise_jobs(admin, database, scope, project, BlobStore(Path(directory))))

    from tools.postgres_effect_queue_checks import exercise as exercise_effect_queue
    checks.extend(exercise_effect_queue(admin, database, scope, project, other, private))

    identity.membership(scope.workspace, project, other.principal, "reader")
    assert workflow.get(other, project, "first") is not None
    rejected(psycopg.errors.InsufficientPrivilege,
             lambda: workflow.create(other, project, mission_id="reader-write", goal="denied", key="reader-write"))
    rejected(psycopg.errors.InsufficientPrivilege,
             lambda: queue.leave(other, project, "queue-proof", key="reader-queue", expected_version=2))
    identity.revoke(scope.workspace, other.principal)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: workflow.get(other, private, "secret"))
    rejected(StorageError, lambda: database.resolve_verified_identity(scope.workspace, provider="browser", subject="second"))
    checks.append("reader_cannot_write_and_revoked_principal_cannot_read")

    with admin.transaction():
        admin.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        assert journal.verify(admin, scope.workspace)["healthy"]
        assert pg_graph.verify(admin, scope.workspace)["healthy"]
    checks.append("journal_envelopes_chain_and_head_verify")
    return checks


def exercise_jobs(admin, database, scope, project, blobs):
    jobs = JobStore(database, blobs)
    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(lambda _: jobs.accept(scope, project, job_id="job-proof", kind="planning",
                                               request={"prompt": "fixture"}), range(8)))
    rejected(StorageError, lambda: jobs.accept(scope, project, job_id="job-proof", kind="planning", request={"different": True}))
    first = jobs.claim(scope, project, "job-proof", expected_version=0)
    assert first["request"] == {"prompt": "fixture"} and first["attempt"] == 1
    rejected(StorageError, lambda: jobs.claim(scope, project, "job-proof", expected_version=0))
    rejected(StorageError, lambda: jobs.finish(scope, project, "job-proof", uuid4(), result={"ok": True}))
    jobs.finish(scope, project, "job-proof", first["token"], error_code="provider_unavailable")
    jobs.finish(scope, project, "job-proof", first["token"], error_code="provider_unavailable")
    rejected(StorageError, lambda: jobs.finish(scope, project, "job-proof", first["token"], error_code="different"))
    jobs.retry(scope, project, "job-proof", expected_version=2, reason="provider restored")
    second = jobs.claim(scope, project, "job-proof", expected_version=3)
    assert second["attempt"] == 2
    rejected(StorageError, lambda: jobs.finish(scope, project, "job-proof", first["token"], result={"stale": True}))
    jobs.finish(scope, project, "job-proof", second["token"], result={"ok": True})
    jobs.finish(scope, project, "job-proof", second["token"], result={"ok": True})
    job = jobs.get(scope, project, "job-proof")
    assert [attempt["status"] for attempt in job["attempts"]] == ["error", "done"]
    assert blobs.read_json(job["result_ref"]) == {"ok": True}
    jobs.accept(scope, project, job_id="job-expired", kind="planning", request={})
    stale = jobs.claim(scope, project, "job-expired", expected_version=0)
    admin.execute("UPDATE agentos.jobs SET lease_until=clock_timestamp()-interval '1 second' WHERE id='job-expired'")
    assert jobs.expire(scope, project) == 1
    rejected(StorageError, lambda: jobs.finish(scope, project, "job-expired", stale["token"], result={"late": True}))
    assert jobs.get(scope, project, "job-expired")["attempts"][0]["error_code"] == "worker_outcome_unknown"
    assert jobs.expire(scope, project) == 0
    return ["durable_job_requests_retries_and_results_preserve_attempt_history",
            "expired_job_workers_are_fenced_without_automatic_retry"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
