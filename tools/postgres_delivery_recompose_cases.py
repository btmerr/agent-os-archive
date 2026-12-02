"""Disposable native red-composition parking, evidence and attention cases."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

from agentos import corrective_replan, policy
from agentos.graph import GraphError
from agentos.storage import delivery_attempts, delivery_recompose
from agentos.storage.database import StorageError
from agentos.storage.delivery_recovery_cards import offer
from agentos.storage.graph import GraphStore
from agentos.workflow import WorkflowCommand
from tools.postgres_core_proof import rejected


def recompose_cases(service, reader, other, partial, draft, store):
    import psycopg

    graph = service.graph
    def evidence(run, pr, record, *, attempt, **changes):
        gate = {"base": "a" * 40, "candidate": record.head_commit, "disposition": "verification_failed",
                "verification_command": ["python3", "-m", "unittest", "fixture"],
                "verification_exit_code": 1, "verification_stdout_tail": "fixture test failed",
                "verification_stderr_tail": "fixture detail", **changes}
        service._record_prospective_merge_gate(run, pr, {"effect": "prospective_merge_gate", "run": run.id,
            "url": record.url, "attempt": attempt, "delegated_by": "fixture", **gate})
        return gate
    def pair(run, pr, record):
        evidence(run, pr, record, attempt=1)
        return evidence(run, pr, record, attempt=2, base="c" * 40)
    def block(label, run, pr, record, gate):
        return service._record_recompose_blockage(label, run, pr, record, gate, "fixture")
    def cards(label):
        return [node for _, node in graph.neighbors(label, edge_type="decides", direction="in")
                if node.payload.get("kind") == "auto_merge_blocked"]
    def retry(label):
        row = service._mission_row(label)
        store.apply(graph.scope, graph.project, WorkflowCommand(mission_id=label, to_state="DRAFT_READY",
            trigger="retry_pipeline", expected_version=row["workflow_version"]), key=f"{label}:{row['workflow_version']}:retry")

    run, pr, record, _ = draft("recompose-atomic")
    gate = pair(run, pr, record)
    before = graph.mutation_token()
    edge = GraphStore.put_edge
    def interrupted(tx, src, dst, kind, **options):
        edge(tx, src, dst, kind, **options)
        if kind == "decides":
            raise RuntimeError("fixture interrupted card after workflow and outbox")
    with (patch.object(GraphStore, "put_edge", new=interrupted),
          patch.object(service, "_run_effects") as effects,
          patch.object(corrective_replan, "attempt") as planner,
          patch.object(service.notifier, "notify") as notify):
        rejected(RuntimeError, lambda: block("recompose-atomic", run, pr, record, gate))
        assert not any(mock.called for mock in (effects, planner, notify))
    assert graph.mutation_token() == before and service.reducer.current("recompose-atomic") == ("DRAFT_READY", 5)
    assert not cards("recompose-atomic")
    with (patch.object(service, "_run_effects") as effects,
          patch.object(corrective_replan, "attempt", return_value=None) as planner,
          patch.object(service.notifier, "notify") as notify):
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: block("recompose-atomic", run, pr, record, gate), range(2)))
        assert results[0] == results[1] and results[0]["blocker"] == "recompose_reverify"
        assert effects.call_count == planner.call_count == notify.call_count == 1
    assert service.reducer.current("recompose-atomic") == ("RECOMPOSE_BLOCKED", 6)
    card = cards("recompose-atomic")[0]
    assert card.payload["options"] == ["acknowledge"]
    assert "python3 -m unittest fixture" in card.payload["why_now"]
    event = graph.require(effects.call_args.args[0].event_id)
    assert event.payload["detail"]["verification_stderr_tail"] == "fixture detail"
    assert "stayed red" in service._mission_row("recompose-atomic")["blocked_reason"]
    retry("recompose-atomic")
    before = graph.mutation_token()
    rejected(StorageError, lambda: block("recompose-atomic", run, pr, record, gate))
    assert graph.mutation_token() == before
    gate = pair(run, pr, record)
    with (patch.object(policy, "get_bool", return_value=False),
          patch.object(corrective_replan, "attempt", return_value=None) as planner,
          patch.object(service.notifier, "notify") as notify):
        block("recompose-atomic", run, pr, record, gate)
        planner.assert_called_once()
        notify.assert_not_called()
    assert len(cards("recompose-atomic")) == 1
    answer = graph.put_node("Answer", {"choice": "acknowledge"}, {"creator": "fixture"})
    graph.put_edge(answer.id, card.id, "answers")
    retry("recompose-atomic")
    gate = pair(run, pr, record)
    with (patch.object(policy, "get_bool", return_value=True),
          patch.object(corrective_replan, "attempt", return_value=None),
          patch.object(service.notifier, "notify") as notify):
        block("recompose-atomic", run, pr, record, gate)
        notify.assert_called_once()
    assert len(cards("recompose-atomic")) == 2

    for name, changes in (("missing-first", None), ("green", {"disposition": "green"}),
                          ("wrong-head", {"candidate": "d" * 40}), ("wrong-number", {"attempt": 3}),
                          ("invalid-base", {"base": "not-a-commit"})):
        run, pr, record, _ = draft("recompose-" + name)
        if changes is not None:
            evidence(run, pr, record, attempt=1)
        gate = evidence(run, pr, record, **{"attempt": 2, **(changes or {})})
        before = graph.mutation_token()
        rejected(StorageError, lambda: block("recompose-" + name, run, pr, record, gate))
        assert graph.mutation_token() == before

    label = "recompose-bindings"
    run, pr, record, _ = draft(label)
    gate = pair(run, pr, record)
    before = graph.mutation_token()
    rejected(StorageError, lambda: block(label, run, pr, record, {**gate, "base": "e" * 40}))
    rejected(StorageError, lambda: block("wrong-mission", run, pr, record, gate))
    rejected(StorageError, lambda: block(label, replace(run, digest="wrong"), pr, record, gate))
    rejected(StorageError, lambda: block(label, run, replace(pr, digest="wrong"), record, gate))
    rejected(psycopg.errors.InsufficientPrivilege,
             lambda: reader._record_recompose_blockage(label, run, pr, record, gate, "fixture"))
    for target, error in ((other, GraphError), (partial, StorageError)):
        rejected(error, lambda: delivery_recompose.park(target, label, run, pr, record, gate,
            why="fixture", detail={}, card_payload={}, reraise=False))
    assert graph.mutation_token() == before
    review = graph.put_node("Review", {"approve": True, "head_commit": record.head_commit}, {"creator": "fixture"})
    graph.put_edge(run.id, review.id, "reviewed_by")
    card, _ = offer(graph, label, run.id, record, mode="merge", live={"state": "OPEN"})
    claim = delivery_attempts.reserve(graph, card, label, approver="fixture", expected_epoch=service.registry.epoch)
    before = graph.mutation_token()
    rejected(StorageError, lambda: block(label, run, pr, record, gate))
    assert graph.mutation_token() == before and service.reducer.current(label) == ("DRAFT_READY", 5)
    delivery_attempts.abort_unissued(graph, claim)
    # A successful corrective successor uses the existing cancellation and
    # withdrawal path. No obsolete blockage notification is sent afterwards.
    def supersede(service, mission_id, failure_text):
        assert "fixture detail" in failure_text and len(cards(mission_id)) == 1
        with graph.transaction() as tx:
            from agentos.storage.delivery_settlement import withdraw
            tx.apply_workflow(WorkflowCommand(mission_id=mission_id, to_state="CANCELLED", trigger="cancel",
                expected_version=6, detail={"reason": "fixture successor"}))
            withdraw(tx, mission_id, "fixture successor")
        return {"mission_id": "fixture successor"}
    with (patch.object(corrective_replan, "attempt", side_effect=supersede),
          patch.object(service.notifier, "notify") as notify):
        block(label, run, pr, record, gate)
        notify.assert_not_called()
    assert service.reducer.current(label) == ("CANCELLED", 7)
    assert graph.neighbors(cards(label)[0].id, edge_type="answers", direction="in")[0][1].payload["choice"] == "withdrawn"
