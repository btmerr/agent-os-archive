"""Read and compare imported admission holds; reconciliation is a separate action."""

from .admission_source import TABLES, current
from .database import StorageError, require_project, validate_pair_page
from .journal import envelopes


class AdmissionHoldStore:
    def __init__(self, database):
        self.database = database

    def page(self, scope, project, *, after=None, limit=100):
        validate_pair_page(after, limit, error="storage.invalid_admission_page")
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project)
            query = "SELECT kind,source_id,mission_id,recorded_run_id,run_evidence_present,evidence_id,workflow_version,status,source_position "
            query += "FROM admission_holds WHERE workspace_id=%s AND project_id=%s"
            parameters = [scope.workspace, project]
            if after is not None:
                query += " AND (kind,source_id)>(%s,%s)"
                parameters.extend(after)
            rows = conn.execute(query + " ORDER BY kind,source_id LIMIT %s", (*parameters, limit + 1)).fetchall()
            return {"items": rows[:limit], "next_after": [rows[limit-1]["kind"], rows[limit-1]["source_id"]] if len(rows) > limit else None}


def verify(conn, workspace, blobs):
    """Compare every archive and adopted row against its journal baseline."""
    from psycopg.rows import dict_row

    expected = {}
    counts = dict.fromkeys(TABLES, 0)
    for fact in envelopes(conn, workspace, "admission_hold.baseline"):
        archive = blobs.read_json(fact["payload"]["legacy_ref"])
        state = current(archive["kind"], archive["row"], archive["binding"])
        key = (state["kind"], state["source_id"])
        if (archive["schema"] != "agentos.legacy-admission-row.v1" or archive["project"] != fact["project"]
                or fact["payload"]["current"] != state or fact["version"] != 0 or key in expected):
            raise StorageError("storage.admission_archive_mismatch")
        expected[key] = state | {"project_id": fact["project"], "source_position": fact["position"]}
        counts[state["kind"]] += 1
    receipts = list(envelopes(conn, workspace, "admission_holds.imported"))
    if (len(receipts) > 1 or expected and not receipts
            or receipts and receipts[0]["payload"] != {"rows": counts, "claims_transferred": False}):
        raise StorageError("storage.admission_receipt_mismatch")
    from .admission_reconciliation import apply_history
    archives_verified = len(expected)
    apply_history(conn, workspace, expected, blobs)
    actual = {}
    with conn.cursor(row_factory=dict_row) as cursor:
        for row in cursor.execute("SELECT * FROM agentos.admission_holds WHERE workspace_id=%s", (workspace,)):
            del row["workspace_id"]
            row["project_id"] = str(row["project_id"])
            actual[(row["kind"], row["source_id"])] = row
    differences = sorted(key for key in actual.keys() | expected.keys() if actual.get(key) != expected.get(key))
    return {"equal": not differences, "rows": counts, "archives_verified": archives_verified,
            "difference_count": len(differences), "differences": [list(key) for key in differences[:100]]}
