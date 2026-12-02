"""Atomically adopt recorded planner output without rewinding native authority."""

from .conversations import ConversationStore, _lineage, _view
from .database import StorageError, require_project
from .workflow import WorkflowStore


def _check_revision(prior, revision, mission, lineage):
    if prior is None:
        return
    if prior["revision_id"] is None:
        raise StorageError("storage.planning_binding_reconciliation_required")
    if prior["revision_id"] not in lineage:
        raise StorageError("storage.planning_view_stale")
    if prior["revision_id"] == revision and prior["mission_id"] not in (None, mission):
        raise StorageError("storage.planning_view_conflict")


class PlanningStore:
    def __init__(self, graph):
        self.graph = graph

    def absorb(self, root, view):
        database, scope, project = self.graph.database, self.graph.scope, self.graph.project
        revision, mission = view["conversation_id"], view.get("mission_id")
        if view.get("decision_id") and not mission:
            raise StorageError("storage.planning_mission_required")
        with database.transaction(scope) as conn:
            require_project(conn, scope, project, write=True)
            actual_root, lineage = _lineage(conn, scope, project, revision)
            if actual_root != root:
                raise StorageError("storage.planning_root_mismatch")
            prior = conn.execute("SELECT * FROM conversation_bindings WHERE workspace_id=%s AND project_id=%s "
                                 "AND conversation_root=%s FOR UPDATE", (scope.workspace, project, root)).fetchone()
            _check_revision(prior, revision, mission, lineage)
            if not prior or (prior["revision_id"], prior["mission_id"]) != (revision, mission):
                ConversationStore(database).bind_in_transaction(conn, scope, project, revision, mission,
                                                                 expected_version=prior["version"] if prior else -1)
            if mission:
                WorkflowStore(database).adopt_recorded(conn, scope, project, mission,
                                                       conversation_id=revision, decision_id=view.get("decision_id"))
            return _view(prior) if prior else None
