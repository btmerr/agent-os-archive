"""Versioned queue bookkeeping; this never reserves capacity or launches work."""

from datetime import datetime, timezone
import json

from agentos.queue_history import apply_fact
from .commands import execute
from .database import StorageError, require_project
from .graph import GraphStore
from .journal import append


def _state(row):
    return {"mission_id": row["mission_id"], "interval": row["interval"],
            "entered_at": row["entered_at"].astimezone(timezone.utc).isoformat() if row["entered_at"] else None}


def _view(row):
    return {**_state(row), "present": True, "version": row["version"], "source_position": row["source_position"]}


class QueueStore:
    def __init__(self, database):
        self.database = database

    def _current(self, conn, scope, project, mission, expected_version):
        if type(expected_version) is not int or expected_version < -1:
            raise ValueError("storage.invalid_queue_version")
        row = self._read_current(conn, scope, project, mission)
        if (row["version"] if row else -1) != expected_version:
            raise StorageError("storage.queue_stale_version")
        return row

    @staticmethod
    def _read_current(conn, scope, project, mission):
        return conn.execute("SELECT * FROM queue_entries WHERE workspace_id=%s AND project_id=%s AND mission_id=%s FOR UPDATE",
                            (scope.workspace, project, mission)).fetchone()

    def _enter(self, conn, scope, project, mission, prior, at):
        if prior and prior["entered_at"]:
            return _view(prior), False
        entered = at or conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"].astimezone(timezone.utc).isoformat()
        current = {"mission_id": mission, "entered_at": entered, "interval": prior["interval"] + 1 if prior else 1}
        return self._write(conn, scope, project, mission, prior, current, "queue.entered"), True

    def _leave(self, conn, scope, project, mission, prior):
        if prior is None:
            return {"present": False, "mission_id": mission, "version": -1}, False
        if prior["entered_at"] is None:
            return _view(prior), False
        return self._write(conn, scope, project, mission, prior, {**_state(prior), "entered_at": None}, "queue.left"), True

    def change_current(self, scope, project, mission, *, entered_at=None):
        """Internal service bookkeeping against current authority under one lock.

        Entry returns only the newly opened interval; exit returns whether one
        closed. External commands keep their explicit version checks below.
        """
        if entered_at is not None and (not isinstance(entered_at, datetime) or entered_at.tzinfo is None):
            raise ValueError("storage.queue_time_requires_timezone")
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project, write=True)
            if entered_at is not None:
                row = conn.execute("SELECT state FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                                   (scope.workspace, project, mission)).fetchone()
                if row is None or row["state"] != "APPROVED":
                    raise StorageError("storage.queue_mission_not_current_approved")
            prior = self._read_current(conn, scope, project, mission)
            if entered_at is None:
                return self._leave(conn, scope, project, mission, prior)[1]
            current, changed = self._enter(conn, scope, project, mission, prior, entered_at.astimezone(timezone.utc).isoformat())
            return current["interval"] if changed else None

    def _write(self, conn, scope, project, mission, prior, current, kind):
        version = prior["version"] + 1 if prior else 0
        body = {"schema": "agentos.queue-history.v1", "kind": kind, "mission": mission,
                "prior": _state(prior) if prior else None, "current": current}
        graph = GraphStore(conn, scope, project)
        event = graph.put_node("Event", body, {"creator": str(scope.principal), "mission": mission})
        graph.put_edge(mission, event.id, "produced")
        position = append(conn, scope, project, stream=f"queue:{mission}", version=version, kind=kind, payload=body)
        row = conn.execute("INSERT INTO queue_entries VALUES(%s,%s,%s,%s,%s,%s,%s) "
                           "ON CONFLICT(workspace_id,mission_id) DO UPDATE SET entered_at=EXCLUDED.entered_at,"
                           "interval=EXCLUDED.interval,version=EXCLUDED.version,source_position=EXCLUDED.source_position RETURNING *",
                           (scope.workspace, project, mission, current["entered_at"], current["interval"], version, position)).fetchone()
        return _view(row)

    def enter(self, scope, project, mission, *, key, expected_version, expected_mission_version, at=None):
        if type(expected_mission_version) is not int or expected_mission_version < 0:
            raise ValueError("storage.invalid_mission_version")
        if at is not None and (not isinstance(at, datetime) or at.tzinfo is None):
            raise ValueError("storage.queue_time_requires_timezone")
        at = at.astimezone(timezone.utc).isoformat() if at else None
        payload = {"mission": mission, "project": str(project), "expected_version": expected_version,
                   "expected_mission_version": expected_mission_version, "at": at}

        def mutate(conn):
            mission_row = conn.execute("SELECT state,version FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                                       (scope.workspace, project, mission)).fetchone()
            if mission_row is None or mission_row["version"] != expected_mission_version or mission_row["state"] != "APPROVED":
                raise StorageError("storage.queue_mission_not_current_approved")
            prior = self._current(conn, scope, project, mission, expected_version)
            return self._enter(conn, scope, project, mission, prior, at)[0]

        return execute(self.database, scope, project, "queue.enter", key, payload, mutate)

    def leave(self, scope, project, mission, *, key, expected_version):
        payload = {"mission": mission, "project": str(project), "expected_version": expected_version}

        def mutate(conn):
            prior = self._current(conn, scope, project, mission, expected_version)
            return self._leave(conn, scope, project, mission, prior)[0]

        return execute(self.database, scope, project, "queue.leave", key, payload, mutate)

    def get(self, scope, project, mission):
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project)
            row = conn.execute("SELECT * FROM queue_entries WHERE workspace_id=%s AND project_id=%s AND mission_id=%s",
                               (scope.workspace, project, mission)).fetchone()
            return _view(row) if row else None


def comparison(conn, workspace):
    """Cold replay in a caller-owned stable admin snapshot; no repair or dispatch."""
    from psycopg.rows import dict_row

    states, expected = {}, {}
    with conn.cursor(name="replay_queue") as cursor:
        cursor.execute("SELECT version,position,body FROM agentos.journal WHERE workspace_id=%s "
                       "AND kind IN ('queue.entered','queue.left','queue.baseline') ORDER BY position", (workspace,))
        for version, position, raw in cursor:
            body = json.loads(bytes(raw))["payload"]
            mission = body["mission"]
            if version != (expected[mission]["version"] + 1 if mission in expected else 0):
                raise StorageError("storage.queue_history_version_gap")
            apply_fact(states, body)
            expected[mission] = {**states[mission], "present": True, "version": version, "source_position": position}
    with conn.cursor(row_factory=dict_row) as cursor:
        actual = {row["mission_id"]: _view(row) for row in cursor.execute(
            "SELECT * FROM agentos.queue_entries WHERE workspace_id=%s", (workspace,))}
    differences = sorted(key for key in actual.keys() | expected.keys() if actual.get(key) != expected.get(key))
    return {"equal": not differences, "differences": differences[:100], "difference_count": len(differences), "rows": len(actual)}
