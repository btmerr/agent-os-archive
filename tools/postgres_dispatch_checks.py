"""Native queued-dispatch observations using disposable state and no executors."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from agentos.service import MissionService, ServiceError
from agentos.storage.database import Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_observations import counter
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import ObservedEvent, WorkflowCommand
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import bound_approval


def exercise_dispatch(admin, database, scope, reader, host, root, payload):
    import psycopg

    catalog = IdentityAdmin(admin)
    project = catalog.project(scope.workspace, "dispatch fixture")
    catalog.membership(scope.workspace, project, scope.principal, "owner")
    catalog.membership(scope.workspace, project, reader, "reader")
    graph = ProjectGraph(database, scope, project)
    def service_for(target):
        return MissionService(target, state_root=root / "dispatch", engines={}, oracle_transports={},
            persistence=PostgresServicePersistence(target, host=host, notification_channels=[]))
    service = service_for(graph)
    reading = service_for(ProjectGraph(database, Scope(scope.workspace, reader), project))
    workflow = WorkflowStore(database)
    for label in ("dispatch-a", "dispatch-b", "dispatch-c"):
        workflow.create(scope, project, mission_id=label, goal=payload["goal"], key=label, mission_payload=payload,
                        decision_id=bound_approval(graph, payload))
        workflow.apply(scope, project, WorkflowCommand(mission_id=label, to_state="APPROVED", trigger="approve",
                       expected_version=0), key=f"approve:{label}")
    before = graph.mutation_token()
    rejected(psycopg.errors.InsufficientPrivilege, reading.dispatch_queued)
    assert graph.mutation_token() == before
    # Actual start_run performs assessment and queueing; absent engines cannot run.
    with patch.object(service, "_spawn_local_candidate", side_effect=AssertionError("fixture must never launch")):
        assert service.dispatch_queued() == []
    queued = {label: graph.queue_entry(label) for label in graph.approved_mission_ids()}
    assert all(row["entered_at"] for row in queued.values())
    assert service.dispatch_queued() == []
    assert all(graph.queue_entry(label) == row for label, row in queued.items())
    original = service.start_run
    attempted = []
    def fail_first(*, mission_id):
        attempted.append(mission_id)
        if mission_id == "dispatch-a":
            raise RuntimeError("fixture private diagnostic must not be retained")
        return original(mission_id=mission_id)
    with patch.object(service, "start_run", side_effect=fail_first):
        assert service.dispatch_queued() == []
    assert attempted == ["dispatch-a", "dispatch-b", "dispatch-c"]
    assert counter(graph, "dispatch_failures") == 1
    assert "dispatch failed: RuntimeError" in service._mission_row("dispatch-a")["blocked_reason"]
    evidence = graph.produced_events("dispatch-a", kind="service.counter_incremented")
    assert len(evidence) == 1 and "private diagnostic" not in str(evidence[0].payload)
    before = graph.mutation_token()
    with patch("agentos.storage.service_observations.increment", side_effect=RuntimeError("fixture journal failure")):
        rejected(RuntimeError, lambda: service._record_dispatch_failure("dispatch-a", ServiceError("fixture.failed")))
    assert graph.mutation_token() == before
    # A concurrent state winner must not be rewritten or counted as failure.
    service.cancel("dispatch-b")
    before = graph.mutation_token()
    service._record_dispatch_failure("dispatch-b", RuntimeError("late failure"))
    assert graph.mutation_token() == before and counter(graph, "dispatch_failures") == 1
    row = service._mission_row("dispatch-c")
    workflow.apply(scope, project, ObservedEvent(mission_id="dispatch-c", to_state="RECOVERY_REQUIRED",
                   trigger="launch_failed", expected_version=row["workflow_version"], blocked="recorded launch failure"),
                   key="park-dispatch-c")
    service._record_dispatch_failure("dispatch-c", RuntimeError("observed failure"))
    assert service._mission_row("dispatch-c")["blocked_reason"] == "recorded launch failure"
    assert counter(graph, "dispatch_failures") == 2
    # A StorageError keeps its stable code; the same failure on every tick is written once.
    refused = StorageError("storage.launch_reconciliation_required")
    assert service._record_dispatch_failure("dispatch-a", refused) is True
    assert "dispatch failed: storage.launch_reconciliation_required" in service._mission_row("dispatch-a")["blocked_reason"]
    before = graph.mutation_token()
    assert service._record_dispatch_failure("dispatch-a", refused) is False
    assert graph.mutation_token() == before and counter(graph, "dispatch_failures") == 3
    with ThreadPoolExecutor(max_workers=3) as workers:
        list(workers.map(lambda _: service._bump_counter("fixture.concurrent"), range(9)))
    assert counter(reading.graph, "fixture.concurrent") == 9
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading._bump_counter("fixture.concurrent"))
    assert not graph.nodes_of_type("Run")
    assert service.notifier.close() == reading.notifier.close() == []
