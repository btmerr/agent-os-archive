"""SQLite mission reads behind the service's named persistence interface."""

import sqlite3


class SqliteMissionRows:
    def __init__(self, graph):
        self.graph = graph

    def read(self, *, mission_id=None, mission_ids=None, states=None, repository_root=None,
             bound=None, limit=None, tolerate_missing=False, review_blocked=False):
        clauses, params = [], []
        if mission_id is not None:
            clauses.append("m.mission_id = ?")
            params.append(mission_id)
        if mission_ids is not None:
            if not mission_ids:
                return []
            if len(mission_ids) > 1000:
                raise ValueError("storage.mission_page_required")
            clauses.append("m.mission_id IN (" + ",".join("?" for _ in mission_ids) + ")")
            params.extend(mission_ids)
        if repository_root is not None:
            clauses.append("json_extract(n.payload, '$.repository.root') = ?")
            params.append(repository_root)
        if bound is not None:
            clauses.append("(m.updated_at < ? OR (m.updated_at = ? AND m.mission_id < ?))")
            params.extend((bound[0], bound[0], bound[1]))
        if review_blocked:
            clauses.extend(("COALESCE(w.state,m.state)='FAILED'", "m.blocked_reason LIKE ?",
                            "m.conversation_id IS NOT NULL", "m.run_id IS NOT NULL"))
            params.append("overseer blocked:%")
        with self.graph.lock:
            conn = self.graph.operational()
            if states:
                placeholders = ",".join("?" for _ in states)
                clauses.append(f"COALESCE(w.state, m.state) IN ({placeholders})")
                params.extend(states)
            sql = ("SELECT m.*, w.state AS _workflow_state, w.version AS _workflow_version "
                   "FROM missions AS m LEFT JOIN mission_workflow AS w ON w.mission_id=m.mission_id ")
            if repository_root is not None:
                sql += "JOIN nodes AS n ON n.id=m.mission_id"
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY m.updated_at DESC, m.mission_id DESC"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(limit)
            try:
                rows = conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError as exc:
                if tolerate_missing and "no such table: missions" in str(exc):
                    return []
                raise
        records = []
        for row in rows:
            record = dict(row)
            state = record.pop("_workflow_state")
            version = record.pop("_workflow_version")
            if state is not None:
                record["state"], record["workflow_version"] = state, int(version)
            else:
                record["workflow_version"] = 0
            records.append(record)
        return records
