"""Native advisory choices evidence with a scripted audit result."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agentos import choices_auditor as audits
from agentos.storage.database import StorageError
from agentos.storage.graph import GraphStore
from tools.postgres_core_proof import rejected


def exercise_choices_audit(service, reading, other):
    import psycopg

    graph = service.graph
    mission = graph.put_node("Mission", {"goal": "choices audit fixture"}, {"creator": "fixture"})
    run = graph.put_node("Run", {"engine": "claude"}, {"creator": "fixture", "mission": mission.id})
    graph.put_edge(mission.id, run.id, "executed_as")
    ledger = service._record_executor_decision_ledger(mission.id, run, "fixture completed", changed=True)
    result = audits.AuditResult("completed", "stub", "Fixture advisory observation", [], [], {})
    def record(*, target=graph, head="b" * 40, binding=None, source=ledger):
        return audits.record_choices_audit(graph=target, mission=mission, run=run, worktree_path="/fixture/not-read",
            ledger=source, base_commit="a" * 40, head_commit=head, manifest_digest="sha256:fixture",
            manifest_payload={}, transports=[], stream_dir=Path("/fixture/not-written"), binding_review=binding)

    before = graph.mutation_token()
    with patch.object(audits, "audit_choices", return_value=result) as callback:
        rejected(psycopg.errors.InsufficientPrivilege, lambda: record(target=reading.graph))
        callback.assert_not_called()
        assert graph.mutation_token() == before
        with ThreadPoolExecutor(max_workers=4) as workers:
            records = list(workers.map(lambda _: record(), range(4)))
        assert len({node.id for node in records}) == 1
        assert all(node.payload["non_binding"] and node.payload["read_only"] for node in records)
        calls = callback.call_count
        before = graph.mutation_token()
        assert record().id == records[0].id and callback.call_count == calls
        assert graph.mutation_token() == before

        original_edge = GraphStore.put_edge
        def failed_edge(transaction, src, dst, kind, **options):
            if src == run.id:
                raise RuntimeError("fixture audit edge failure")
            return original_edge(transaction, src, dst, kind, **options)
        with patch.object(GraphStore, "put_edge", new=failed_edge):
            rejected(RuntimeError, lambda: record(head="c" * 40))
        assert graph.mutation_token() == before
        assert record(head="c" * 40).id != records[0].id

        detached_payload = {**dict(records[0].payload), "head_commit": "d" * 40}
        detached = graph.put_node("Evidence", detached_payload, {"creator": "fixture"})
        other.put_node("Evidence", detached_payload, {"creator": "private fixture"})
        calls = callback.call_count
        assert record(head="d" * 40).id == detached.id and callback.call_count == calls

        wrong_ledger = graph.put_node("Evidence", {"schema": "executor-decision-ledger.v1", "run": "another-run"}, {"creator": "fixture"})
        graph.put_edge(run.id, wrong_ledger.id, "produced")
        calls = callback.call_count
        rejected(StorageError, lambda: record(head="e" * 40, source=wrong_ledger))
        assert callback.call_count == calls
        review = graph.put_node("Review", {"reviewer_engine": "fixture-reviewer", "head_commit": "f" * 40,
                                           "manifest_digest": "sha256:fixture"}, {"creator": "fixture"})
        graph.put_edge(run.id, review.id, "reviewed_by")
        rejected(StorageError, lambda: record(head="e" * 40, binding=review))
        assert record(head="f" * 40, binding=review).payload["binding_review"]["id"] == review.id
