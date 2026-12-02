"""Cold replay comparison for native process records and recovery epochs."""

import json

from .database import StorageError
from .process_registry import snapshot


def comparison(conn, workspace):
    from psycopg.rows import dict_row

    expected, fences = {}, {}
    with conn.cursor(name="process_registry_history") as cursor:
        cursor.execute("SELECT position,version,body FROM agentos.journal WHERE workspace_id=%s "
                       "AND kind LIKE 'process.%%' ORDER BY position", (workspace,))
        for position, version, raw in cursor:
            envelope = json.loads(bytes(raw))
            body = envelope["payload"]
            if envelope["kind"] == "process.fenced":
                project = body["project_id"]
                epoch = fences[project]["epoch"] + 1 if project in fences else 1
                if body["epoch"] != epoch or version != epoch - 1 or envelope["project"] != project:
                    raise StorageError("storage.process_fence_history_invalid")
                fences[project] = {"project_id": project, "epoch": epoch, "source_position": position}
            else:
                run = body["run_node_id"]
                prior = expected.get(run)
                if (version != (prior["version"] + 1 if prior else 0)
                        or body["version"] != version or body["project_id"] != envelope["project"]
                        or envelope["kind"] not in ("process.recorded", "process.marked", "process.sampled", "process.reconciliation_required")):
                    raise StorageError("storage.process_registry_history_invalid")
                expected[run] = {**body, "source_position": position}
    with conn.cursor(row_factory=dict_row) as cursor:
        actual = {row["run_node_id"]: {**snapshot(row), "source_position": row["source_position"]}
                  for row in cursor.execute("SELECT * FROM agentos.process_registry WHERE workspace_id=%s", (workspace,))}
        observed = {row["project_id"]: dict(row) for row in cursor.execute(
            "SELECT project_id::text,epoch,source_position FROM agentos.process_registry_fences WHERE workspace_id=%s", (workspace,))}
    changed = sorted(run for run in actual.keys() | expected.keys() if actual.get(run) != expected.get(run))
    return {"equal": not changed and observed == fences, "rows": len(actual), "fences": len(observed), "mismatched_rows": changed}
