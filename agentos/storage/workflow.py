"""Native PostgreSQL workflow transactions; reuse the existing state machine.

This is a storage boundary, not an approval API. Callers must still enforce
Mission digest/base binding and the service's existing action authorization.
"""

from dataclasses import asdict
import json
from uuid import uuid5

from agentos.mission_contract import mission_contract
from agentos.transitions import check_transition
from agentos.workflow import WorkflowReducer, WorkflowError, WorkflowResult, WorkflowCursor, effect_intents
from agentos.ids import ulid, utc_now
from .database import StorageError, require_project
from .journal import append
from .graph import GraphStore
from .commands import execute
from .capacity_history import cancel_mission


def creation_body(project, mission_id, goal, navigation):
    if not isinstance(mission_id, str) or not 1 <= len(mission_id) <= 128:
        raise ValueError("storage.invalid_mission_id")
    if not isinstance(goal, str) or not goal.strip():
        raise ValueError("storage.invalid_goal")
    if any(value is not None and (not isinstance(value, str) or not value) for value in navigation.values()):
        raise ValueError("storage.invalid_mission_navigation")
    return {"mission_id": mission_id, "project_id": str(project), "goal": goal,
            "state": "SPEC_READY", "version": 0, "run_id": None, "blocked_reason": None, "navigation": navigation}


def record_creation(conn, scope, project, body):
    position = append(conn, scope, project, stream=f"mission:{body['mission_id']}", version=0, kind="mission.created", payload=body)
    conn.execute("INSERT INTO missions(workspace_id,id,project_id,state,version,goal,source_position) VALUES(%s,%s,%s,'SPEC_READY',0,%s,%s)",
                 (scope.workspace, body["mission_id"], project, body["goal"], position))
    return {**body, "source_position": position}


class WorkflowStore:
    def __init__(self, database):
        self.database = database

    def create(self, scope, project, *, mission_id: str, goal: str, key: str, mission_payload=None,
               conversation_id=None, decision_id=None):
        navigation = {"conversation_id": conversation_id, "decision_id": decision_id}
        body = creation_body(project, mission_id, goal, navigation)
        mission_payload = {"goal": goal} if mission_payload is None else mission_payload
        if mission_contract(mission_payload).goal != goal:
            raise ValueError("storage.mission_goal_mismatch")

        def mutate(conn):
            graph = GraphStore(conn, scope, project)
            graph.put_node("Mission", mission_payload, {"creator": str(scope.principal)}, node_id=mission_id)
            for identity, node_type, edge_type in ((conversation_id, "Conversation", "proposes"),
                                                   (decision_id, "Decision", "decides")):
                if identity is not None:
                    if conn.execute("SELECT 1 FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND id=%s AND type=%s",
                                    (scope.workspace, project, identity, node_type)).fetchone() is None:
                        raise StorageError("storage.invalid_mission_navigation")
                    graph.put_edge(identity, mission_id, edge_type)
            return record_creation(conn, scope, project, body)

        return execute(self.database, scope, project, "mission.create", key, {**body, "mission": mission_payload}, mutate)

    def adopt_recorded(self, conn, scope, project, mission_id, *, conversation_id, decision_id):
        """Adopt the Planner's immutable Mission, never recreate or reset it."""
        require_project(conn, scope, project, write=True)
        mission = GraphStore(conn, scope, project, project_only=True).require(mission_id)
        if mission.type != "Mission":
            raise StorageError("storage.planning_mission_required")
        navigation = {"conversation_id": conversation_id, "decision_id": decision_id}
        body = creation_body(project, mission_id, mission_contract(mission.payload).goal, navigation)
        for identity, node_type, edge in ((conversation_id, "Conversation", "proposes"), (decision_id, "Decision", "decides")):
            if identity is not None and conn.execute(
                    "SELECT 1 FROM graph_nodes n JOIN graph_edges e ON e.workspace_id=n.workspace_id AND e.project_id=n.project_id AND e.src=n.id "
                    "WHERE n.workspace_id=%s AND n.project_id=%s AND n.id=%s AND n.type=%s AND e.dst=%s AND e.type=%s AND e.kind='asserted' LIMIT 1",
                    (scope.workspace, project, identity, node_type, mission_id, edge)).fetchone() is None:
                raise StorageError("storage.planning_navigation_mismatch")
        current = conn.execute("SELECT * FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s", (scope.workspace, project, mission_id)).fetchone()
        if current:
            origin = conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND stream=%s "
                                  "AND kind IN ('mission.created','mission.baseline') ORDER BY version LIMIT 1",
                                  (scope.workspace, project, f"mission:{mission_id}")).fetchone()
            if origin is None or json.loads(bytes(origin["body"]))["payload"].get("navigation") != navigation:
                raise StorageError("storage.planning_navigation_mismatch")
            return current
        return record_creation(conn, scope, project, body)

    def apply(self, scope, project, request, *, key: str):
        WorkflowReducer._validate(request)
        payload = {**asdict(request), "input_kind": request.kind, "project_id": str(project)}
        return execute(self.database, scope, project, "mission.transition", key, payload,
                       lambda conn: self.apply_in_transaction(conn, scope, project, request))

    @staticmethod
    def apply_in_transaction(conn, scope, project, request):
        WorkflowReducer._validate(request)
        require_project(conn, scope, project, write=True)
        current = conn.execute("SELECT * FROM missions WHERE workspace_id=%s AND id=%s "
                               "AND project_id=%s FOR UPDATE",
                               (scope.workspace, request.mission_id, project)).fetchone()
        if current is None:
            raise StorageError("storage.mission_unavailable")
        if current["version"] != request.expected_version:
            raise WorkflowError("workflow.stale_version")
        from .delivery_attempts import ensure_transition
        ensure_transition(GraphStore(conn, scope, project, project_only=True), request.mission_id,
                          current["run_id"], request.to_state)
        if request.run_id is not None and conn.execute(
                "SELECT 1 FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND id=%s AND type='Run'",
                (scope.workspace, project, request.run_id)).fetchone() is None:
            raise StorageError("storage.workflow_run_unavailable")
        check_transition(current["state"], request.to_state, request.trigger)
        version = current["version"] + 1
        at = utc_now()
        effects = effect_intents(current["state"], request.to_state, trigger=request.trigger)
        intents = [{"id": str(uuid5(scope.workspace, f"effect:{request.mission_id}:{version}:{ordinal}")),
                    "ordinal": ordinal, "effect": effect} for ordinal, effect in enumerate(effects)]
        body = {"mission_id": request.mission_id, "project_id": str(project),
                "goal": current["goal"], "state": request.to_state, "version": version,
                "run_id": request.run_id if request.run_id is not None else current["run_id"],
                "blocked_reason": request.blocked, "prior_state": current["state"],
                "trigger": request.trigger, "input_kind": request.kind, "at": at,
                "effects": list(effects), "effect_intents": intents, "detail": dict(request.detail or {})}
        graph = GraphStore(conn, scope, project)
        event = graph.put_node("Event", {
            "kind": "workflow.transition", "mission": request.mission_id, "at": at,
            "prior_version": version - 1, "version": version, "prior_state": current["state"],
            "state": request.to_state, "trigger": request.trigger, "input_kind": request.kind,
            "actor": request.actor, "blocked": request.blocked, "run_id": request.run_id,
            "effects": list(effects), "detail": dict(request.detail or {}),
        }, {"creator": str(scope.principal), "mission": request.mission_id})
        graph.put_edge(request.mission_id, event.id, "produced")
        body["event_id"] = event.id
        position = append(conn, scope, project, stream=f"mission:{request.mission_id}",
                          version=version, kind="mission.transitioned", payload=body)
        conn.execute("UPDATE missions SET state=%s,version=%s,run_id=%s,blocked_reason=%s,"
                     "source_position=%s,updated_at=clock_timestamp() WHERE workspace_id=%s AND id=%s",
                     (body["state"], version, body["run_id"], body["blocked_reason"], position,
                      scope.workspace, request.mission_id))
        if request.to_state == "CANCELLED":
            cancel_mission(conn, scope, project, request.mission_id)
        for intent in intents:
            conn.execute("INSERT INTO effects(workspace_id,id,project_id,mission_id,source_position,ordinal,effect) "
                         "VALUES(%s,%s,%s,%s,%s,%s,%s)",
                         (scope.workspace, intent["id"], project, request.mission_id, position,
                          intent["ordinal"], intent["effect"]))
        return {**body, "source_position": position}

    def get(self, scope, project, mission_id):
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project)
            return conn.execute("SELECT * FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                                (scope.workspace, project, mission_id)).fetchone()


class PostgresWorkflowReducer:
    """The service reducer interface over native, scoped workflow transactions."""

    def __init__(self, graph):
        self.graph = graph
        self.store = WorkflowStore(graph.database)

    def current(self, mission_id):
        row = self.store.get(self.graph.scope, self.graph.project, mission_id)
        if row is None:
            raise StorageError("storage.mission_unavailable")
        return row["state"], row["version"]

    def cursor(self, mission_id):
        return WorkflowCursor(mission_id, *self.current(mission_id))

    def apply(self, request):
        row = self.store.apply(self.graph.scope, self.graph.project, request, key=ulid())
        return self.result(request, row)

    @staticmethod
    def result(request, row):
        return WorkflowResult(
            mission_id=request.mission_id, prior_state=row["prior_state"], state=row["state"],
            prior_version=row["version"] - 1, version=row["version"], trigger=row["trigger"],
            input_kind=row["input_kind"], event_id=row["event_id"], effects=tuple(row["effects"]),
            blocked=request.blocked, run_id=request.run_id, at=row["at"])
