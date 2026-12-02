"""Cold workflow comparison and retention of imported authority evidence."""

import json

from .database import StorageError
from .projections import _FIELDS
from .mission_blockers import KIND as BLOCKER, replay as replay_blocker


def check_version(kind, version, prior):
    if (kind == "mission.baseline" and prior is not None
            or kind != "mission.baseline" and version != (prior + 1 if prior is not None else 0)
            or type(version) is not int or version < 0):
        raise StorageError("storage.projection_version_gap")


def comparison(conn, workspace):
    from psycopg.rows import dict_row

    expected = {}
    with conn.cursor(name="workflow_replay") as cursor:
        cursor.execute("SELECT position,body FROM agentos.journal WHERE workspace_id=%s "
                       "AND kind IN ('mission.created','mission.transitioned','mission.baseline','mission.blocker_updated') ORDER BY position", (workspace,))
        for position, raw in cursor:
            envelope = json.loads(bytes(raw))
            body = envelope["payload"]
            mission = body["mission_id"]
            prior = expected.get(mission)
            if envelope["kind"] == BLOCKER:
                replay_blocker(body, prior)
            else:
                check_version(envelope["kind"], body["version"], prior["version"] if prior else None)
            if (envelope["kind"] != BLOCKER and body["version"] != envelope["version"]
                    or body["project_id"] != envelope["project"]):
                raise StorageError("storage.workflow_history_envelope_mismatch")
            expected[mission] = {**{field: body[field] for field in _FIELDS}, "source_position": position}
    with conn.cursor(row_factory=dict_row) as cursor:
        actual = {row["mission_id"]: dict(row) for row in cursor.execute(
            "SELECT id AS mission_id,project_id::text,goal,state,version,run_id,blocked_reason,source_position "
            "FROM agentos.missions WHERE workspace_id=%s", (workspace,))}
    different = sorted(key for key in actual.keys() | expected.keys() if actual.get(key) != expected.get(key))
    return {"equal": not different, "mismatched_rows": different, "current_rows": len(actual)}


def verify_archives(conn, workspace, blobs):
    from .workflow_source import mission_state, timestamp

    verified = 0
    with conn.cursor(name="workflow_archives") as cursor:
        cursor.execute("SELECT body FROM agentos.journal WHERE workspace_id=%s "
                       "AND kind IN ('mission.baseline','effect.baseline')", (workspace,))
        for (raw,) in cursor:
            envelope = json.loads(bytes(raw))
            body = envelope["payload"]
            archive = blobs.read_json(body["legacy_ref"])
            if archive["project"] != envelope["project"]:
                raise StorageError("storage.legacy_workflow_archive_mismatch")
            if envelope["kind"] == "mission.baseline":
                state = mission_state(archive["mission"], archive["workflow"], archive["node"], archive["project"])
                if (archive["schema"] != "agentos.legacy-workflow-row.v1"
                        or state != {key: body[key] for key in _FIELDS}
                        or "navigation" in body and body["navigation"] != {
                            field: archive["mission"][field] for field in ("conversation_id", "decision_id")}
                        or timestamp(archive["mission"]["updated_at"]) != body["updated_at"]):
                    raise StorageError("storage.legacy_workflow_archive_mismatch")
                row = conn.execute("SELECT updated_at FROM agentos.missions WHERE workspace_id=%s AND id=%s "
                                   "AND source_position=%s", (workspace, body["mission_id"], envelope["position"])).fetchone()
                if row and timestamp(row[0].isoformat()) != body["updated_at"]:
                    raise StorageError("storage.legacy_workflow_time_drift")
            else:
                from .workflow_import import effect_state
                from psycopg.rows import dict_row

                expected = effect_state(workspace, archive["row"], archive["project"])
                if archive["schema"] != "agentos.legacy-workflow-effect.v1" or expected != body["current"]:
                    raise StorageError("storage.legacy_workflow_archive_mismatch")
                with conn.cursor(row_factory=dict_row) as current:
                    actual = current.execute("SELECT id::text,project_id::text,mission_id,ordinal,effect,state,"
                        "attempts,receipt_id,version,claim_token,lease_until FROM agentos.effects "
                        "WHERE workspace_id=%s AND id=%s AND source_position=%s",
                        (workspace, expected["id"], envelope["position"])).fetchone()
                if actual != expected:
                    raise StorageError("storage.legacy_workflow_effect_drift")
            verified += 1
    return verified
