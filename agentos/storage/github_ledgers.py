"""Scoped provider-ledger evidence; no token minting or webhook execution."""

from .database import StorageError, require_project
from .github_source import current, TABLES
from .journal import envelopes


class GitHubLedgerStore:
    def __init__(self, database):
        self.database = database

    def delivery(self, scope, project, delivery_id):
        """Return a recorded delivery ID and audit pointer, never raw payload data."""
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project)
            return conn.execute("SELECT delivery_id,graph_event_id,event,received_at FROM github_webhook_deliveries "
                                "WHERE workspace_id=%s AND project_id=%s AND delivery_id=%s",
                                (scope.workspace, project, delivery_id)).fetchone()

    def repositories(self, scope, project, *, after=0, limit=100):
        if type(after) is not int or not 0 <= after < 2**63 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("storage.github_repository_page_invalid")
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project)
            rows = conn.execute("SELECT repository_id,full_name,installation_id,recorded_active,delivery_id,status "
                "FROM github_repository_links WHERE workspace_id=%s AND project_id=%s AND repository_id>%s "
                "ORDER BY repository_id LIMIT %s", (scope.workspace, project, after, limit + 1)).fetchall()
            return {"items": rows[:limit], "next_after": rows[limit-1]["repository_id"] if len(rows) > limit else None}


def verify(conn, workspace, blobs):
    """Retain every source row and raw delivery body while comparing native state."""
    from psycopg.rows import dict_row

    reports = {}
    for ledger, table in TABLES.items():
        identity = "delivery_id" if ledger == "deliveries" else "repository_id"
        expected = {}
        for fact in envelopes(conn, workspace, "github_ledger." + ledger):
            body = fact["payload"]
            archive = blobs.read_json(body["legacy_ref"])
            row = archive["row"]
            if ledger == "deliveries":
                blobs.read(row["payload_json"])
            state = current(ledger, row)
            key = row[identity]
            if (archive["schema"] != "agentos.legacy-github-ledger-row.v1" or archive["ledger"] != ledger
                    or archive["project"] != fact["project"] or body["current"] != state
                    or fact["version"] != 0 or key in expected):
                raise StorageError("storage.github_ledger_archive_mismatch")
            expected[key] = state | {"project_id": fact["project"], "source_position": fact["position"]}
        with conn.cursor(row_factory=dict_row) as cursor:
            actual = {}
            for row in cursor.execute(f"SELECT * FROM agentos.{table} WHERE workspace_id=%s", (workspace,)):
                del row["workspace_id"]
                row["project_id"] = str(row["project_id"])
                actual[row[identity]] = row
        differences = sorted(key for key in actual.keys() | expected.keys() if actual.get(key) != expected.get(key))
        reports[ledger] = {"equal": not differences, "rows": len(actual), "archives_verified": len(expected),
                           "difference_count": len(differences), "differences": differences[:100]}
    receipts = list(envelopes(conn, workspace, "github_ledgers.imported"))
    counts = {ledger: report["archives_verified"] for ledger, report in reports.items()}
    if len(receipts) > 1 or any(counts.values()) and not receipts or receipts and receipts[0]["payload"]["rows"] != counts:
        raise StorageError("storage.github_ledger_receipt_mismatch")
    from .github_runtime import verify as verify_runtime
    runtime = verify_runtime(conn, workspace, blobs)
    return {"equal": runtime['equal'] and all(report["equal"] for report in reports.values()), **reports,
            "runtime": runtime,
            "artifact_references_verified": sum(counts.values()) + counts["deliveries"]}
