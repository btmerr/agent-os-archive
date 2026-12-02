"""Read and compare retained process evidence; no handles, signals, or sampling."""

import math

from .database import StorageError, require_project, validate_pair_page
from .journal import envelopes


COLUMNS = {
    "process": "run_node_id supervisor_pid run_dir status created_at updated_at".split(),
    "idle_sample": "run_node_id output_bytes cpu_seconds sampled_at window_deltas".split(),
}
FIELDS = "run_id,kind,recorded_status,observed_at,graph_run_present,process_row_present,evidence_only,source_position"


def retained(kind, row, *, graph_run_present, process_row_present):
    """Validate source types without interpreting old measurements as current."""
    valid = kind in COLUMNS and set(row) == set(COLUMNS[kind])
    if valid:
        valid = isinstance(row["run_node_id"], str) and bool(row["run_node_id"])
        strings = ("run_dir", "status", "created_at", "updated_at") if kind == "process" else ("sampled_at", "window_deltas")
        integers = ("supervisor_pid",) if kind == "process" else ("output_bytes",)
        valid &= all(isinstance(row[key], str) or kind == "idle_sample" and row[key] is None for key in strings)
        valid &= all(type(row[key]) is int and -(2**63) <= row[key] < 2**63
                     or kind == "idle_sample" and row[key] is None for key in integers)
        if kind == "idle_sample" and row["cpu_seconds"] is not None:
            valid &= type(row["cpu_seconds"]) in (int, float) and math.isfinite(row["cpu_seconds"])
    if not valid or type(graph_run_present) is not bool or type(process_row_present) is not bool:
        raise StorageError("storage.legacy_process_row_invalid")
    return {"run_id": row["run_node_id"], "kind": kind,
            "recorded_status": row["status"] if kind == "process" else None,
            "observed_at": row["updated_at"] if kind == "process" else row["sampled_at"],
            "graph_run_present": graph_run_present, "process_row_present": process_row_present,
            "evidence_only": True}


class ProcessObservationStore:
    def __init__(self, database):
        self.database = database

    def page(self, scope, project, *, after=None, limit=100):
        validate_pair_page(after, limit, error="storage.invalid_process_observation_page")
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project)
            query = f"SELECT {FIELDS} FROM process_observations WHERE workspace_id=%s AND project_id=%s"
            parameters = [scope.workspace, project]
            if after is not None:
                query += " AND (run_id,kind)>(%s,%s)"
                parameters.extend(after)
            rows = conn.execute(query + " ORDER BY run_id,kind LIMIT %s", (*parameters, limit + 1)).fetchall()
            items = rows[:limit]
            return {"items": items, "next_after": [items[-1]["run_id"], items[-1]["kind"]] if len(rows) > limit else None}


def verify(conn, workspace, blobs):
    """Cold comparison preserves missing graph/registry evidence, not liveness."""
    from psycopg.rows import dict_row

    expected, counts = {}, dict.fromkeys(COLUMNS, 0)
    for fact in envelopes(conn, workspace, "process_observation.baseline"):
        payload = fact["payload"]
        archive = blobs.read_json(payload["legacy_ref"])
        current = retained(archive["kind"], archive["row"], graph_run_present=archive["graph_run_present"],
                           process_row_present=archive["process_row_present"])
        key = (current["run_id"], current["kind"])
        if (archive["schema"] != "agentos.legacy-process-observation.v1" or archive["project"] != fact["project"]
                or current != payload["current"] or fact["version"] != 0 or key in expected):
            raise StorageError("storage.legacy_process_archive_mismatch")
        expected[key] = current | {"project_id": fact["project"], "source_position": fact["position"]}
        counts[current["kind"]] += 1
    receipts = list(envelopes(conn, workspace, "process_observations.imported"))
    if (len(receipts) > 1 or expected and not receipts
            or receipts and receipts[0]["payload"] != {"rows": counts, "process_authority_transferred": False}):
        raise StorageError("storage.legacy_process_receipt_mismatch")
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(f"SELECT project_id,{FIELDS} FROM agentos.process_observations WHERE workspace_id=%s", (workspace,))
        actual = {(row["run_id"], row["kind"]): dict(row) | {"project_id": str(row["project_id"])} for row in rows}
    differences = sorted(key for key in expected.keys() | actual.keys() if expected.get(key) != actual.get(key))
    return {"equal": not differences, "rows": counts, "difference_count": len(differences),
            "differences": [list(key) for key in differences[:100]], "archives_verified": len(expected)}
