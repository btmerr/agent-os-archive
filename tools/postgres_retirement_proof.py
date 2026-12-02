"""Disposable proof of native public retirement and grooming answers."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.errors import ServiceError
from agentos.graph import GraphError
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.identity import IdentityAdmin
from agentos.storage.ideas import lifecycle
from agentos.storage.jobs import JobStore
from agentos.storage.planning_attempt import PlanningAttempt
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_core_proof import rejected
from tools.postgres_retirement_batch_checks import exercise_batches
from tools.postgres_groom_offer_checks import exercise_offers
from tools.postgres_groom_batch_offer_checks import exercise_batch_offers
from tools.postgres_groom_reconcile_checks import exercise_reconciliation
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture, proof_cli


def exercise(admin, service, reader, other, blobs):
    import psycopg

    graph = service.graph
    def idea():
        return graph.put_node("Idea", {"text": "fixture idea", "status": "queued", "repository_root": "/fixture"}, {"creator": "fixture"})
    def suggestion(node):
        with graph.transaction() as tx:
            decision = tx.put_node("Decision", {"kind": "queue_groom_retirement", "idea_id": node.id,
                "options": ["retire", "keep"], "suggestion_key": "fixture:" + node.id,
                "authority_sha": "a" * 40, "evidence": [{"kind": "path", "path": "fixture.py"}]}, {"creator": "fixture"})
            tx.put_edge(decision.id, node.id, "decides")
            return decision
    def answer(decision, choice="retire", target=service):
        return target.answer_decision(decision_id=decision.id, choice=choice, approver="fixture")
    def head(node):
        with graph.transaction() as tx:
            return lifecycle(tx, node.id)[0]
    original = idea()
    retired = service.retire_idea(original.id, "  fixture reason  ", actor="fixture", evidence=[{"kind": "fixture"}])
    assert retired["payload"]["retirement_reason"] == "fixture reason"
    assert graph.require(original.id).payload["status"] == "queued" and head(original).id == retired["id"]
    rejected(ServiceError, lambda: service.retire_idea(original.id, "again"))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reader.retire_idea(original.id, "reader"))
    kept = idea()
    keep = suggestion(kept)
    assert answer(keep, "keep")["choice"] == "keep" and head(kept).id == kept.id
    rejected(ServiceError, lambda: answer(keep))
    target = idea()
    decision = suggestion(target)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: answer(decision, target=reader))
    result = answer(decision)
    assert result["retired"]["id"] == head(target).id
    assert result["retired"]["payload"]["retirement_authority_sha"] == "a" * 40
    assert result["retired"]["payload"]["retirement_evidence"] == [{"kind": "path", "path": "fixture.py"}]
    settled = idea()
    settled_decision = suggestion(settled)
    settled_revision = service.retire_idea(settled.id, "retired before answer")
    assert answer(settled_decision)["retired"] is None and head(settled).id == settled_revision["id"]
    raced, stale, claimed, failed = [idea() for _ in range(4)]
    raced_decision, stale_decision, claimed_decision, failed_decision = [suggestion(node) for node in (raced, stale, claimed, failed)]
    def race(_):
        try:
            answer(raced_decision)
            return True
        except ServiceError as exc:
            assert exc.code == "decision.already_answered"
            return False
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sum(workers.map(race, range(2))) == 1
    assert len(graph.neighbors(raced_decision.id, edge_type="answers", direction="in")) == 1
    replacement = graph.put_node("Idea", dict(stale.payload), {"creator": "fixture"})
    graph.put_edge(replacement.id, stale.id, "supersedes")
    rejected(ServiceError, lambda: answer(stale_decision))
    assert graph.neighbors(stale_decision.id, edge_type="answers", direction="in") == []
    jobs = JobStore(graph.database, blobs)
    jobs.accept(graph.scope, graph.project, job_id="active-retirement-fixture", kind="plan", request={"idea_id": claimed.id})
    rejected(ServiceError, lambda: answer(claimed_decision))
    rejected(StorageError, lambda: service.retire_idea(claimed.id, "exemption", planning_job_id="active-retirement-fixture"))
    assert graph.neighbors(claimed_decision.id, edge_type="answers", direction="in") == []
    original_edge = GraphStore.put_edge
    def fail_answer(tx, src, dst, kind, **options):
        result = original_edge(tx, src, dst, kind, **options)
        if kind == "answers":
            raise RuntimeError("fixture answer commit failed")
        return result
    with patch.object(GraphStore, "put_edge", new=fail_answer):
        rejected(RuntimeError, lambda: answer(failed_decision))
    assert head(failed).id == failed.id and graph.neighbors(failed_decision.id, edge_type="answers", direction="in") == []
    assert answer(failed_decision)["retired"] is not None
    conversation_target = idea()
    conversation_decision = suggestion(conversation_target)
    conversation = graph.put_node("Conversation", {"text": "claimed"}, {"creator": "fixture"})
    graph.put_edge(conversation.id, conversation_target.id, "derived_from")
    rejected(ServiceError, lambda: answer(conversation_decision))
    assert head(conversation_target).id == conversation_target.id
    foreign = other.put_node("Idea", {"status": "queued"}, {"creator": "fixture"})
    rejected(GraphError, lambda: service.retire_idea(foreign.id, "wrong project"))
    crossed = idea()
    with graph.database.transaction(graph.scope) as conn:
        GraphStore(conn, graph.scope, other.project).put_edge(foreign.id, crossed.id, "supersedes")
    rejected(StorageError, lambda: service.retire_idea(crossed.id, "crossed lineage"))
    foreign_claim = idea()
    jobs.accept(graph.scope, other.project, job_id="foreign-retirement-fixture", kind="plan", request={"idea_id": foreign_claim.id})
    rejected(ServiceError, lambda: service.retire_idea(foreign_claim.id, "hidden job"))
    answered_elsewhere = suggestion(idea())
    foreign_answer = other.put_node("Answer", {"choice": "keep"}, {"creator": "fixture"})
    with graph.database.transaction(graph.scope) as conn:
        GraphStore(conn, graph.scope, other.project).put_edge(foreign_answer.id, answered_elsewhere.id, "answers")
    rejected(StorageError, lambda: answer(answered_elsewhere, "keep"))
    catalog = IdentityAdmin(admin)
    catalog.membership(graph.scope.workspace, graph.project, reader.graph.scope.principal, "writer")
    rejected(StorageError, lambda: reader.retire_idea(idea().id, "partial visibility"))
    catalog.membership(graph.scope.workspace, graph.project, reader.graph.scope.principal, "reader")
    # A worker can exempt only its own live attempt, with every write fenced.
    claimed_job = jobs.claim(graph.scope, graph.project, "active-retirement-fixture", expected_version=0)
    attempt = PlanningAttempt(graph.database, blobs, graph.scope, graph.project, "active-retirement-fixture", claimed_job["token"])
    from agentos.storage.ideas import retire
    assert retire(attempt.graph(), claimed.id, "planning already satisfied", actor="fixture", planning_job_id=attempt.job_id)
    jobs.finish(graph.scope, graph.project, attempt.job_id, attempt.token, result={"status": "already_satisfied"})
    rejected(StorageError, lambda: retire(attempt.graph(), idea().id, "stale worker", actor="fixture", planning_job_id=attempt.job_id))


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-retirement-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "native retirement")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        blobs = BlobStore(root / "bodies")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, reading):
                exercise(admin, service, reading, ProjectGraph(database, scope, private), blobs)
                exercise_batches(service, reading, blobs)
                exercise_offers(service, reading, blobs)
                exercise_batch_offers(service, reading, blobs)
                exercise_reconciliation(admin, service, reading, ProjectGraph(database, scope, private), blobs)
        finally:
            database.close()
        references = [{"sha256": path.name, "bytes": path.stat().st_size} for path in blobs.root.iterdir()]
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, references):
            pass
        return {"public_retire_preserves_history": True, "groom_answer_and_retirement_atomic": True,
                "concurrent_answer_single_winner": True, "stale_revision_and_planning_claim_refused": True,
                "already_retired_answer_does_not_create_another_revision": True,
                "reader_and_partial_visibility_denied": True, "worker_exemption_requires_live_own_attempt": True,
                "cross_project_lineage_answers_and_planning_claims_refused": True,
                "batch_answers_and_all_retirements_commit_or_rollback_together": True,
                "batch_stale_fingerprint_repository_claims_and_concurrency_checked": True,
                "native_suggestion_create_keep_new_evidence_and_retire": True,
                "offer_deduplication_rollback_and_postcommit_notification": True,
                "batch_creation_overlap_keep_withdrawal_and_atomic_rollback": True,
                "stale_cards_withdraw_once_without_retiring_ideas": True, "native_lifecycle_and_planning_claim_reads": True,
                "cold_restore": True, "production_connected": False}


if __name__ == "__main__":
    proof_cli(prove, __doc__)
