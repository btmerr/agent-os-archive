"""Scoped inspection of preserved policy evidence; never activate a change."""

import json
from collections import Counter

from .database import StorageError, require_project
from .journal import envelopes
from .policy_staging_source import records


def event_reader(conn, workspace):
    from psycopg.rows import tuple_row

    def read(identity):
        with conn.cursor(row_factory=tuple_row) as cursor:
            cursor.execute("SELECT type,payload,project_id FROM agentos.graph_nodes WHERE workspace_id=%s AND id=%s", (workspace, identity))
            row = cursor.fetchone()
        if row is None:
            return None
        return {"type": row[0], "payload": json.loads(bytes(row[1])), "project": str(row[2])}
    return read


class PolicyStagingStore:
    def __init__(self, database):
        self.database = database

    def page(self, scope, project, *, after="", limit=100):
        if not isinstance(after, str) or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("storage.policy_staging_page_invalid")
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project)
            rows = conn.execute("SELECT source_key,event_id,graph_event_id,body,status,source_position FROM policy_staging "
                "WHERE workspace_id=%s AND project_id=%s AND source_key>%s ORDER BY source_key LIMIT %s",
                (scope.workspace, project, after, limit + 1)).fetchall()
            return {"items": rows[:limit], "next_after": rows[limit-1]["source_key"] if len(rows) > limit else None}


def verify(conn, workspace, blobs):
    from psycopg.rows import dict_row

    receipts = list(envelopes(conn, workspace, "policy_staging.imported"))
    if len(receipts) > 1:
        raise StorageError("storage.policy_staging_receipt_mismatch")
    expected, references, classifications = {}, 0, Counter()
    if receipts:
        receipt = receipts[0]["payload"]
        manifest = blobs.read_json(receipt["manifest_ref"])
        if manifest["schema"] != "agentos.legacy-policy-staging.v1":
            raise StorageError("storage.policy_staging_manifest_mismatch")
        references = 1
        for reference in manifest["files"].values():
            blobs.read(reference)
            references += 1
        current_event = event_reader(conn, workspace)
        for identity, observed in manifest["events"].items():
            if observed is not None and current_event(identity) != observed:
                raise StorageError("storage.policy_staging_event_changed")
        for record, event in records(manifest, blobs, lambda identity: manifest["events"][identity]):
            key = record["source_key"]
            project = manifest["projects"][key]
            if key in expected or event and event["project"] != project:
                raise StorageError("storage.policy_staging_project_mismatch")
            expected[key] = {"project_id": project, "body": record}
            classifications.update(record["classification"])
        if set(manifest["projects"]) != set(expected) or receipt["entries"] != len(expected):
            raise StorageError("storage.policy_staging_receipt_mismatch")
    facts = list(envelopes(conn, workspace, "policy_staging.baseline"))
    seen = set()
    for fact in facts:
        record = fact["payload"]
        key = record["source_key"]
        if key in seen or expected.get(key) != {"project_id": fact["project"], "body": record} or fact["version"] != 0:
            raise StorageError("storage.policy_staging_history_mismatch")
        seen.add(key)
        expected[key] |= {"source_key": key, "event_id": record["event_id"], "graph_event_id": record["graph_event_id"],
                          "status": "reconciliation_required", "source_position": fact["position"]}
    if seen != set(expected):
        raise StorageError("storage.policy_staging_history_mismatch")
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute("SELECT project_id,source_key,event_id,graph_event_id,body,status,source_position "
                              "FROM agentos.policy_staging WHERE workspace_id=%s", (workspace,)).fetchall()
    actual = {row["source_key"]: dict(row) | {"project_id": str(row["project_id"])} for row in rows}
    differences = sorted(key for key in actual.keys() | expected.keys() if actual.get(key) != expected.get(key))
    return {"equal": not differences, "entries": len(actual), "difference_count": len(differences),
            "classification_counts": dict(sorted(classifications.items())),
            "references_verified": references, "activation_available": False}
