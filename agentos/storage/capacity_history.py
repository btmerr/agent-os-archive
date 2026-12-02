"""Capacity history, drift comparison and restore fencing; never dispatches."""

from .database import StorageError
from .journal import append, envelopes
from .process_registry import snapshot


def record(conn, scope, project, row):
    position = append(conn, scope, project, stream=f"capacity:{row['reservation_id']}",
                      version=row["version"], kind="capacity.changed", payload=snapshot(row))
    conn.execute("UPDATE capacity_claims SET source_position=%s WHERE workspace_id=%s AND reservation_id=%s",
                 (position, scope.workspace, row["reservation_id"]))
    return snapshot(row)


def fence(conn, scope, project):
    rows = conn.execute("UPDATE capacity_claims SET status='reconciliation_required',token=NULL,lease_until=NULL,version=version+1 "
                        "WHERE workspace_id=%s AND project_id=%s AND status IN ('reserved','dispatched') RETURNING *",
                        (scope.workspace, project)).fetchall()
    for row in rows:
        record(conn, scope, project, row)
    return len(rows)


def cancel_mission(conn, scope, project, mission_id):
    """Revoke dispatch in the cancellation transaction; retain uncertain occupancy.

    The workspace writer lock serializes this with begin(), so a reserved claim
    proves no dispatch right was consumed. Expiry alone cannot prove an external
    outcome for a dispatched or already fenced claim.
    """
    rows = conn.execute("UPDATE capacity_claims SET status=CASE WHEN status='reserved' THEN 'released' "
                        "ELSE 'reconciliation_required' END,token=NULL,lease_until=NULL,version=version+1 "
                        "WHERE workspace_id=%s AND project_id=%s AND mission_id=%s "
                        "AND status IN ('reserved','dispatched') RETURNING *",
                        (scope.workspace, project, mission_id)).fetchall()
    for row in rows:
        record(conn, scope, project, row)


def comparison(conn, workspace):
    from psycopg.rows import dict_row

    expected = {}
    for event in envelopes(conn, workspace, "capacity.changed"):
        body = event["payload"]
        identity = body["reservation_id"]
        prior = expected.get(identity)
        if (body["version"] != (prior["version"] + 1 if prior else 0) or body["version"] != event["version"]
                or body["project_id"] != event["project"] or event["stream"] != f"capacity:{identity}"):
            raise StorageError("storage.capacity_history_invalid")
        expected[identity] = {**body, "source_position": event["position"]}
    with conn.cursor(row_factory=dict_row) as cursor:
        actual = {row["reservation_id"]: {**snapshot(row), "source_position": row["source_position"]}
                  for row in cursor.execute("SELECT * FROM agentos.capacity_claims WHERE workspace_id=%s", (workspace,))}
    differences = sorted(key for key in expected.keys() | actual.keys() if expected.get(key) != actual.get(key))
    return {"equal": not differences, "rows": len(actual), "mismatched_rows": differences}
