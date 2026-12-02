"""Atomic per-channel enqueue for a live native workflow notification claim."""

import json
from uuid import UUID

from .database import StorageError


def enqueue(graph, mission, payload, claim):
    try:
        effect_id, token = UUID(payload["workflow_effect_id"]), UUID(str(claim["claim_owner"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise StorageError("storage.notification_claim_required") from None
    with graph.transaction() as tx:
        current = tx.require(mission.id)
        if current.type != "Mission" or current.digest != mission.digest:
            raise StorageError("storage.notification_mission_mismatch")
        row = tx.conn.execute("SELECT e.*,j.body, e.lease_until>clock_timestamp() AS live FROM effects e JOIN journal j "
            "ON j.workspace_id=e.workspace_id AND j.position=e.source_position WHERE e.workspace_id=%s "
            "AND e.project_id=%s AND e.id=%s", (tx.scope.workspace, tx.project, effect_id)).fetchone()
        if row is None or row["mission_id"] != mission.id or row["effect"] != "notify_terminal":
            raise StorageError("storage.notification_effect_mismatch")
        fact = json.loads(bytes(row["body"]))
        if (fact["kind"] != "mission.transitioned" or fact["payload"]["state"] != payload["state"]
                or fact["payload"]["mission_id"] != mission.id or payload["transition"] != str(effect_id)
                or row["claim_token"] != token or str(effect_id) != str(claim.get("effect_id"))):
            raise StorageError("storage.notification_effect_mismatch")
        prior = tx.conn.execute("SELECT n.id FROM graph_nodes n JOIN graph_edges e "
            "ON e.workspace_id=n.workspace_id AND e.project_id=n.project_id AND e.src=n.id "
            "WHERE n.workspace_id=%s AND n.project_id=%s AND n.type='Receipt' AND e.dst=%s "
            "AND e.type='receipt_of' AND e.kind='asserted' "
            "AND convert_from(n.payload,'UTF8')::jsonb->>'effect'='state_notification' "
            "AND convert_from(n.payload,'UTF8')::jsonb->>'channel'=%s "
            "AND convert_from(n.payload,'UTF8')::jsonb->>'workflow_effect_id'=%s LIMIT 1",
            (tx.scope.workspace, tx.project, mission.id, payload["channel"], str(effect_id))).fetchone()
        if prior:
            return None
        if row["state"] != "claimed" or not row["live"] or row["version"] != claim.get("claim_version"):
            raise StorageError("storage.notification_claim_lost")
        receipt = tx.put_node("Receipt", payload, {"creator": "agentos"})
        tx.put_edge(receipt.id, mission.id, "receipt_of")
        return receipt
