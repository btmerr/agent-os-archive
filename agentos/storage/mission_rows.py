"""Scoped current-state reads for the existing mission projection contract."""

from datetime import datetime, timezone
import json

from .database import StorageError, require_project


class PostgresMissionRows:
    def __init__(self, database, scope, project):
        self.database, self.scope, self.project = database, scope, project

    def all_current(self, *, states=None, repository_root=None):
        """Compatibility collection in bounded pages of one stable snapshot."""
        result, bound = [], None
        with self.database.read_snapshot(self.scope):
            while True:
                page = self.read(states=states, repository_root=repository_root, bound=bound, limit=1000)
                result.extend(page)
                if len(page) < 1000:
                    return result
                bound = (page[-1]['updated_at'], page[-1]['mission_id'])

    def read(self, *, mission_id=None, mission_ids=None, states=None, repository_root=None,
             bound=None, limit=None, tolerate_missing=False, review_blocked=False, probe=False):
        if limit is None and mission_id is not None:
            limit = 1
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("storage.mission_page_required")
        if type(probe) is not bool:
            raise ValueError("storage.mission_page_required")
        clauses, params = ["m.workspace_id=%s", "m.project_id=%s"], [self.scope.workspace, self.project]
        if mission_id is not None:
            clauses.append("m.id=%s")
            params.append(mission_id)
        if mission_ids is not None:
            if len(mission_ids) > 1000:
                raise ValueError("storage.mission_page_required")
            clauses.append("m.id=ANY(%s)")
            params.append(list(mission_ids))
        if states:
            clauses.append("m.state=ANY(%s)")
            params.append(list(states))
        if repository_root is not None:
            clauses.append("m.graph_repository_root=%s")
            params.append(repository_root)
        if review_blocked:
            clauses.extend(("m.state='FAILED'", "m.blocked_reason LIKE %s", "m.run_id IS NOT NULL",
                            "origin.conversation_id IS NOT NULL"))
            params.append("overseer blocked:%")
        if bound is not None:
            try:
                at, identity = bound
                at = datetime.fromisoformat(at)
                if at.tzinfo is None or not isinstance(identity, str) or not identity:
                    raise ValueError()
            except (ValueError, TypeError):
                raise ValueError("storage.invalid_mission_cursor") from None
            clauses.append("(m.updated_at,m.id)<(%s,%s)")
            params.extend((at, identity))
        # Navigation and its referenced nodes are validated in this statement's
        # snapshot, including when a caller already owns a write transaction.
        # The origin subquery extracts the ids first. A JSON operator is not
        # leakproof, so comparing ref.id to it directly runs after every
        # row's access check and scans every node of that type.
        navigation_valid = ' AND '.join(
            "(origin." + field + " IS NULL OR EXISTS ("
            "SELECT 1 FROM graph_nodes ref WHERE ref.workspace_id=m.workspace_id AND ref.project_id=m.project_id "
            "AND ref.type='" + node_type + "' AND ref.id=origin." + field + "))"
            for field, node_type in (("conversation_id", "Conversation"), ("decision_id", "Decision")))
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            if repository_root is not None:
                from .query_documents import available
                if not available(conn, self.scope, self.project, 'Mission'):
                    clauses[clauses.index('m.graph_repository_root=%s')] = (
                        "(SELECT convert_from(n.payload,'UTF8')::jsonb #>> '{repository,root}' "
                        "FROM graph_nodes n WHERE n.workspace_id=m.workspace_id AND n.project_id=m.project_id "
                        "AND n.id=m.id)=%s")
            rows = conn.execute(
                "SELECT m.id AS mission_id,m.state,m.version AS workflow_version,"
                "m.run_id,m.blocked_reason,m.updated_at,origin.body AS origin," + navigation_valid + " AS navigation_valid "
                "FROM missions m "
                "LEFT JOIN LATERAL (SELECT body,"
                "convert_from(body,'UTF8')::jsonb #>> '{payload,navigation,conversation_id}' AS conversation_id,"
                "convert_from(body,'UTF8')::jsonb #>> '{payload,navigation,decision_id}' AS decision_id "
                "FROM journal j WHERE j.workspace_id=m.workspace_id "
                "AND j.project_id=m.project_id AND j.stream='mission:'||m.id "
                "AND j.kind IN ('mission.created','mission.baseline') ORDER BY j.version LIMIT 1) origin ON true "
                "WHERE m.graph_present AND " + " AND ".join(clauses) + " ORDER BY m.updated_at DESC,m.id DESC LIMIT %s",
                [*params, limit + int(probe)]).fetchall()
            records = []
            for row in rows:
                origin = row.pop("origin")
                navigation = json.loads(bytes(origin))["payload"].get("navigation") if origin else None
                if (not isinstance(navigation, dict)
                        or set(navigation) != {"conversation_id", "decision_id"}
                        or any(value is not None and (not isinstance(value, str) or not value)
                               for value in navigation.values())):
                    raise StorageError("storage.mission_navigation_unavailable")
                if not row.pop('navigation_valid'):
                    raise StorageError("storage.mission_navigation_unavailable")
                row["updated_at"] = row["updated_at"].astimezone(timezone.utc).isoformat(timespec="microseconds")
                records.append({**row, **navigation})
            return records
