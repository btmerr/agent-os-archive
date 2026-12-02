"""Adopt verified workflow state; imported effects never become dispatchable."""

from uuid import uuid5

from agentos.postgres_import import _private_snapshot
from .database import StorageError, require_project
from .graph import verify as verify_graph
from .journal import append
from .workflow_history import comparison, verify_archives
from .workflow_source import source_rows, graph_manifest, mission_state, timestamp


def effect_state(workspace, row, project):
    state = "delivered" if row["delivered_at"] is not None else "failed" if row["failed_at"] is not None else "ambiguous"
    return {"id": str(uuid5(workspace, f"legacy-workflow-effect:{row['effect_id']}")),
            "project_id": str(project), "mission_id": row["mission_id"], "ordinal": row["ordinal"],
            "effect": row["effect"], "state": state, "attempts": row["attempt_count"],
            "receipt_id": row["receipt_id"] or row["failure_receipt_id"], "version": 0,
            "claim_token": None, "lease_until": None}


def import_workflows(conn, snapshot, scope, *, mission_projects, blobs):
    """Admin-only, atomic import into empty native Mission/effect domains.

    Requires the graph imported from this same snapshot. Exact source ledgers
    are archived; unmatched history refuses. Claims are not portable authority.
    All unfinished effects require explicit reconciliation before any replay.
    """
    from psycopg.rows import dict_row

    with _private_snapshot(snapshot) as graph, conn.transaction():
        if not graph.verify_integrity()["healthy"]:
            raise StorageError("storage.legacy_workflow_graph_unhealthy")
        source = graph.operational()
        rows = source_rows(source)
        if set(mission_projects) != {row["mission_id"] for row in rows["missions"]}:
            raise StorageError("storage.legacy_workflow_mapping_mismatch")
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
            raise StorageError("storage.legacy_workflow_admin_required")
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as runtime:
            runtime.execute("SELECT agentos.require_access(NULL,false)")
            for project in set(mission_projects.values()):
                require_project(runtime, scope, project, write=True)
            if runtime.execute("SELECT position FROM journal_heads WHERE workspace_id=%s FOR UPDATE", (scope.workspace,)).fetchone() is None:
                raise StorageError("storage.workspace_unavailable")
            if (runtime.execute("SELECT 1 FROM missions WHERE workspace_id=%s LIMIT 1", (scope.workspace,)).fetchone()
                    or runtime.execute("SELECT 1 FROM effects WHERE workspace_id=%s LIMIT 1", (scope.workspace,)).fetchone()
                    or runtime.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND "
                                       "(stream LIKE 'mission:%%' OR stream LIKE 'effect:%%') LIMIT 1", (scope.workspace,)).fetchone()):
                raise StorageError("storage.legacy_workflow_target_not_empty")
            manifest = graph_manifest(conn, source, scope.workspace, blobs)
            if not verify_graph(conn, scope.workspace)["healthy"]:
                raise StorageError("storage.legacy_workflow_graph_unhealthy")
            workflows = {row["mission_id"]: row for row in rows["mission_workflow"]}
            archives, unresolved = [], []
            for row in rows["missions"]:
                mission, project = row["mission_id"], mission_projects[row["mission_id"]]
                node = dict(source.execute("SELECT id,payload,digest FROM nodes WHERE id=? AND type='Mission'", (mission,)).fetchone())
                # Every navigation/authority reference must already belong to the same project.
                links = [mission, row["conversation_id"], row["decision_id"], row["run_id"], workflows[mission]["event_id"]]
                if any(manifest["node_projects"].get(link) != str(project) for link in links if link is not None):
                    raise StorageError("storage.legacy_workflow_scope_mismatch")
                body = mission_state(row, workflows[mission], node, project)
                body["navigation"] = {field: row[field] for field in ("conversation_id", "decision_id")}
                archive = blobs.put_json({"schema": "agentos.legacy-workflow-row.v1", "project": str(project),
                                          "mission": row, "workflow": workflows[mission], "node": node})
                body.update({"legacy_ref": archive, "updated_at": timestamp(row["updated_at"])})
                position = append(runtime, scope, project, stream=f"mission:{mission}", version=body["version"],
                                  kind="mission.baseline", payload=body)
                runtime.execute("INSERT INTO missions(workspace_id,id,project_id,state,version,run_id,blocked_reason,goal,source_position,updated_at) "
                                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                (scope.workspace, mission, project, body["state"], body["version"], body["run_id"],
                                 body["blocked_reason"], body["goal"], position, body["updated_at"]))
                archives.append(archive)
            for row in rows["workflow_effect_outbox"]:
                project = mission_projects[row["mission_id"]]
                if any(manifest["node_projects"].get(link) != str(project)
                       for link in (row["transition_event_id"], row["receipt_id"], row["failure_receipt_id"]) if link is not None):
                    raise StorageError("storage.legacy_workflow_scope_mismatch")
                archive = blobs.put_json({"schema": "agentos.legacy-workflow-effect.v1", "project": str(project), "row": row})
                current = effect_state(scope.workspace, row, project)
                position = append(runtime, scope, project, stream=f"effect:{current['id']}", version=0,
                                  kind="effect.baseline", payload={"current": current, "legacy_ref": archive})
                runtime.execute("INSERT INTO effects(workspace_id,id,project_id,mission_id,source_position,ordinal,effect,state,attempts,receipt_id) "
                                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                (scope.workspace, current["id"], project, current["mission_id"], position, current["ordinal"],
                                 current["effect"], current["state"], current["attempts"], current["receipt_id"]))
                archives.append(archive)
                if current["state"] == "ambiguous":
                    unresolved.append(row["effect_id"])
        if not comparison(conn, scope.workspace)["equal"]:
            raise StorageError("storage.legacy_workflow_comparison_failed")
        verify_archives(conn, scope.workspace, blobs)
        return {"missions": len(rows["missions"]), "effects": len(rows["workflow_effect_outbox"]),
                "source_archives": archives, "unresolved_effects": unresolved, "service_ready": False, "work_launched": False}
