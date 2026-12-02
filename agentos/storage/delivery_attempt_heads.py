"""Current delivery occupancy is a disposable projection of the intent journal."""

from .database import StorageError

FIELDS = ("mission_id", "run_id", "pr_id", "attempt_id", "phase")


def write(tx, payload, version, position):
    tx.conn.execute("INSERT INTO delivery_attempt_heads(workspace_id,project_id,mission_id,run_id,pr_id,attempt_id,phase,version,source_position) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(workspace_id,mission_id) DO UPDATE SET "
        "run_id=EXCLUDED.run_id,pr_id=EXCLUDED.pr_id,attempt_id=EXCLUDED.attempt_id,phase=EXCLUDED.phase,"
        "version=EXCLUDED.version,source_position=EXCLUDED.source_position",
        (tx.scope.workspace, tx.project, *(payload[field] for field in FIELDS), version, position))


def project_idle(tx, *, except_mission=None):
    row = tx.conn.execute("SELECT mission_id FROM delivery_attempt_heads WHERE workspace_id=%s AND project_id=%s "
        "AND phase IN ('reserved','issued') AND (%s::text IS NULL OR mission_id<>%s) LIMIT 1",
        (tx.scope.workspace, tx.project, except_mission, except_mission)).fetchone()
    if row:
        raise StorageError("storage.delivery_repository_held")


def compare(conn, workspace, history):
    from psycopg.rows import dict_row

    expected = {fact["payload"]["mission_id"]: {"project_id": fact["project"],
        **{field: fact["payload"][field] for field in FIELDS}, "version": fact["version"], "source_position": fact["position"]}
        for fact in history.values()}
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute("SELECT project_id,mission_id,run_id,pr_id,attempt_id,phase,version,source_position "
                              "FROM agentos.delivery_attempt_heads WHERE workspace_id=%s", (workspace,))
        actual = {row["mission_id"]: {**row, "project_id": str(row["project_id"]), "attempt_id": str(row["attempt_id"])} for row in rows}
    differences = sorted(key for key in expected.keys() | actual.keys() if expected.get(key) != actual.get(key))
    return {"equal": not differences, "missions": len(actual), "difference_count": len(differences), "differences": differences[:100]}
