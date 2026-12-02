"""Version-bound advisory text; never a workflow transition or effect intent."""

from agentos.ids import utc_now
from agentos.workflow import WorkflowError
from .database import StorageError, require_project
from .graph import GraphStore
from .journal import append

KIND = "mission.blocker_updated"
FIELDS = ("mission_id", "project_id", "goal", "state", "version", "run_id", "blocked_reason")


def replay(payload, prior):
    """An advisory may change only the blocker of the exact previous state."""
    if (prior is None or payload["prior_source_position"] != prior["source_position"]
            or any(payload[field] != prior[field] for field in FIELDS if field != "blocked_reason")
            or payload["blocked_reason"] is not None and not isinstance(payload["blocked_reason"], str)):
        raise StorageError("storage.mission_blocker_history_mismatch")


def set_blocked(graph, mission_id, blocked, *, expected_version, run_id=None, run_states=("RUNNING",)):
    """Return false for a superseded Run, and refuse a stale workflow version.

    A Run-bound advisory applies only while the Build is in one of
    ``run_states``: an executor observation needs RUNNING, and a failed
    Driver advance names VERIFYING or REVIEWING."""
    with graph.database.transaction(graph.scope) as conn:
        return set_blocked_in(conn, graph.scope, graph.project, mission_id, blocked,
                              expected_version=expected_version, run_id=run_id, run_states=run_states)


def set_blocked_in(conn, scope, project, mission_id, blocked, *, expected_version, run_id=None,
                   run_states=("RUNNING",)):
    """Caller owns the transaction, including any Answer recorded with this advisory."""
    if blocked is not None and not isinstance(blocked, str):
        raise ValueError("storage.invalid_mission_blocker")
    if type(expected_version) is not int or expected_version < 0 or run_id is not None and (not isinstance(run_id, str) or not run_id):
        raise ValueError("storage.invalid_mission_blocker_binding")
    require_project(conn, scope, project, write=True)
    row = conn.execute("SELECT id AS mission_id,project_id::text,goal,state,version,run_id,blocked_reason,source_position "
                       "FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s FOR UPDATE",
                       (scope.workspace, project, mission_id)).fetchone()
    if row is None:
        raise StorageError("storage.mission_unavailable")
    if run_id is not None and (row["run_id"] != run_id or row["state"] not in run_states):
        return False
    if row["version"] != expected_version:
        raise WorkflowError("workflow.stale_version")
    if row["blocked_reason"] == blocked:
        return True
    stream = "mission_blocker:" + mission_id
    prior = conn.execute("SELECT max(version) AS version FROM journal WHERE workspace_id=%s AND stream=%s",
                         (scope.workspace, stream)).fetchone()["version"]
    body = {field: row[field] for field in FIELDS}
    body.update(blocked_reason=blocked, prior_source_position=row["source_position"], at=utc_now())
    stored = GraphStore(conn, scope, project)
    event = stored.put_node("Event", {"kind": KIND, "mission": mission_id, "run_id": row["run_id"],
                            "workflow_version": row["version"], "blocked": blocked, "at": body["at"]},
                            {"creator": str(scope.principal)})
    stored.put_edge(mission_id, event.id, "produced")
    body["event_id"] = event.id
    position = append(conn, scope, project, stream=stream, version=prior + 1 if prior is not None else 0,
                      kind=KIND, payload=body)
    conn.execute("UPDATE missions SET blocked_reason=%s,source_position=%s,updated_at=%s "
                 "WHERE workspace_id=%s AND project_id=%s AND id=%s",
                 (blocked, position, body["at"], scope.workspace, project, mission_id))
    return True
