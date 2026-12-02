"""Validate closed legacy workflow ledgers against their recorded graph facts."""

import hashlib
import json
from datetime import datetime

from agentos.mission_contract import mission_contract
from agentos.postgres_import import _source_rows, _row_digest
from agentos.transitions import STATES
from .database import StorageError
from .queue_import import normalized


def timestamp(value):
    return normalized({"mission_id": "timestamp", "entered_at": value, "interval": 1})["entered_at"]


def source_rows(source):
    # Reuse the service's authoritative replay rules without starting a service.
    from agentos.service import _derive_projection_rows, _projection_rows

    columns = {
        "missions": "mission_id state conversation_id decision_id run_id blocked_reason updated_at",
        "mission_workflow": "mission_id state version trigger input_kind effects event_id updated_at",
        "workflow_effect_outbox": "effect_id transition_event_id mission_id workflow_version ordinal effect claim_owner claim_version lease_until attempt_count next_attempt_at delivered_at receipt_id failed_at failure_receipt_id last_error created_at",
    }
    for table, fields in columns.items():
        if {r["name"] for r in source.execute(f"PRAGMA table_info({table})")} != set(fields.split()):
            raise StorageError("storage.legacy_workflow_schema_mismatch")
    actual = {table: _projection_rows(source, table) for table in columns}
    expected = _derive_projection_rows(source)
    # Claims/backoff are coordination state, not reconstructible receipt facts.
    coordination = {"claim_owner", "claim_version", "lease_until", "attempt_count", "next_attempt_at", "last_error"}
    for table in columns:
        # Legacy _set_blocked refreshes missions.updated_at without a workflow
        # transition. Preserve that observed timestamp in the import archive;
        # it is not reconstructible from transition history alone.
        omit = coordination if table == "workflow_effect_outbox" else {"updated_at"} if table == "missions" else set()
        trimmed = lambda rows: [{k: v for k, v in row.items() if k not in omit} for row in rows]
        if trimmed(actual[table]) != trimmed(expected[table]):
            raise StorageError("storage.legacy_workflow_history_mismatch")
    for actual_row, expected_row in zip(actual['missions'], expected['missions']):
        observed, causal = timestamp(actual_row['updated_at']), timestamp(expected_row['updated_at'])
        if observed is None or causal is None or datetime.fromisoformat(observed) < datetime.fromisoformat(causal):
            raise StorageError('storage.legacy_workflow_observation_time_invalid')
    for row in actual["mission_workflow"]:
        if row["state"] not in STATES or type(row["version"]) is not int or not 0 <= row["version"] < 2**63:
            raise StorageError("storage.legacy_workflow_state_invalid")
    for row in actual["workflow_effect_outbox"]:
        for field in ("attempt_count", "claim_version", "ordinal"):
            if type(row[field]) is not int or not 0 <= row[field] < 2**31:
                raise StorageError("storage.legacy_workflow_effect_invalid")
        if row["delivered_at"] is not None and row["failed_at"] is not None:
            raise StorageError("storage.legacy_workflow_effect_invalid")
    return actual


def graph_manifest(conn, source, workspace, blobs):
    rows = conn.execute("SELECT body FROM agentos.journal WHERE workspace_id=%s AND kind='graph.imported'",
                        (workspace,)).fetchall()
    if len(rows) != 1:
        raise StorageError("storage.legacy_workflow_graph_import_required")
    manifest = blobs.read_json(json.loads(bytes(rows[0][0]))["payload"]["manifest_ref"])
    for table in ("nodes", "edges"):
        digest, count = hashlib.sha256(), 0
        for row in _source_rows(source, table):
            _row_digest(digest, tuple(row))
            count += 1
        if manifest["tables"][table] != {"rows": count, "sha256": digest.hexdigest()}:
            raise StorageError("storage.legacy_workflow_graph_snapshot_mismatch")
    return manifest


def mission_state(row, workflow, node, project):
    goal = mission_contract(json.loads(node["payload"])).goal
    if not isinstance(goal, str) or not goal.strip() or timestamp(row["updated_at"]) is None:
        raise StorageError("storage.legacy_workflow_row_invalid")
    return {"mission_id": row["mission_id"], "project_id": str(project), "goal": goal,
            "state": workflow["state"], "version": workflow["version"],
            "run_id": row["run_id"], "blocked_reason": row["blocked_reason"]}
