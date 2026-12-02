"""Native startup safety checks with fake process observations and no providers."""

from unittest.mock import Mock, patch

from agentos.errors import ServiceError
from agentos.runner.process import ProcessHandle
from agentos.service import MissionService
from agentos.storage import startup_reconcile, recovery
from agentos.storage.database import StorageError
from tools.postgres_core_proof import rejected

IDENTITY = {"pid": 4242, "pgid": 4242, "sid": 4242, "started_at": "fixture"}

def exercise_startup(service, reading, *, alternate=None):
    import psycopg
    graph = service.graph
    service.drive_workflow_effects = Mock()
    reading.drive_workflow_effects = Mock()
    with patch.object(service, "startup_canaries_ready", False):
        rejected(ServiceError, service.reconcile)
    service.drive_workflow_effects.assert_not_called()
    rejected(psycopg.errors.InsufficientPrivilege, reading.reconcile)
    reading.drive_workflow_effects.assert_not_called()
    if alternate is not None:
        alternate.drive_workflow_effects = Mock()
        with patch.object(startup_reconcile, "load_recorded_identity", side_effect=AssertionError("foreign host file access")):
            result = alternate.reconcile()
        assert any(item.get("reason") == "storage.startup_other_host" for item in result)
    before = graph.mutation_token()
    for missing in (None, {}, {**IDENTITY, "pid": 9999}):
        with patch.object(startup_reconcile, "load_recorded_identity", return_value=missing), patch.object(MissionService, "poll") as poll:
            result = service.reconcile()
            poll.assert_not_called()
        assert any(item.get("reason") == "storage.startup_process_identity_unavailable" for item in result)
    assert graph.mutation_token() == before
    with patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY), \
            patch.object(ProcessHandle, "outcome", return_value=None), \
            patch.object(startup_reconcile, "identity_still_matches", return_value=False), \
            patch.object(MissionService, "poll") as poll:
        result = service.reconcile()
        poll.assert_not_called()
    assert any(item.get("reason") == "storage.startup_process_identity_changed" for item in result)
    assert graph.mutation_token() == before


def exercise_startup_epoch(service):
    graph = service.graph
    polled = []
    def poll(bound, *, mission_id):
        assert bound.graph is not graph
        polled.append(mission_id)
        recovery.fence_project(graph.database, graph.scope, graph.project, reason="fixture recovery during poll")
        # The in-flight poll is still tied to its original service epoch.
        bound.graph.put_node("Event", {"kind": "must-not-commit"}, {"creator": "fixture"})
        raise AssertionError("stale poll wrote after fence")
    with patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY), \
            patch.object(ProcessHandle, "outcome", return_value={"status": "succeeded"}), \
            patch.object(MissionService, "poll", poll):
        result = service.reconcile()
    assert len(polled) == 1
    assert any(item.get("reason") == "storage.startup_worker_fenced" for item in result)
    before = service.drive_workflow_effects.call_count
    rejected(StorageError, service.reconcile)
    assert service.drive_workflow_effects.call_count == before


def restored_startup(service):
    service.drive_workflow_effects = Mock()
    with patch.object(startup_reconcile, "load_recorded_identity", side_effect=AssertionError("restored PID file access")), \
            patch.object(MissionService, "poll") as poll:
        result = service.reconcile()
        poll.assert_not_called()
    assert any(item.get("reason") == "storage.startup_process_reconciliation_required" for item in result)
