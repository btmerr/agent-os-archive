"""Fenced effect claims. Expiration means uncertain delivery, not safe replay."""

import json
from uuid import uuid4

from .database import StorageError, require_project, writer_snapshot
from .journal import append
from .graph import GraphStore
from agentos.ids import utc_now


CANDIDATE = (
    "SELECT candidate.id,j.body FROM effects AS candidate JOIN journal AS j "
    "ON j.workspace_id=candidate.workspace_id AND j.position=candidate.source_position "
    "WHERE candidate.workspace_id=%s AND candidate.project_id=%s "
    "AND candidate.state='pending' "
    "AND (%s::text IS NULL OR convert_from(j.body,'UTF8')::jsonb "
    "#>> '{payload,event_id}'=%s) "
    "AND NOT EXISTS (SELECT 1 FROM effects AS prior "
    "WHERE prior.workspace_id=candidate.workspace_id "
    "AND prior.source_position=candidate.source_position "
    "AND prior.ordinal<candidate.ordinal AND prior.state NOT IN ('delivered','failed') "
    "AND NOT (prior.effect='cooccurrence_rebuild' AND prior.id=ANY(%s::uuid[]))) "
    "ORDER BY candidate.source_position,candidate.ordinal ")


def due(conn, scope, project, transition_event_id):
    """Whether claim() has anything to expire or claim; a read, no row locks."""
    expired = conn.execute("SELECT 1 FROM effects WHERE workspace_id=%s AND project_id=%s "
                           "AND state='claimed' AND lease_until<=clock_timestamp() LIMIT 1",
                           (scope.workspace, project)).fetchone()
    return expired is not None or conn.execute(
        CANDIDATE + "LIMIT 1", _candidate_parameters(conn, scope, project, transition_event_id)).fetchone() is not None


def _candidate_parameters(conn, scope, project, transition_event_id):
    from .cooccurrence_recovery import ordering_resolutions
    return (scope.workspace, project, transition_event_id, transition_event_id,
            ordering_resolutions(conn, scope, project))


class EffectStore:
    def __init__(self, database):
        self.database = database

    def claim(self, scope, project, *, lease_seconds=60, transition_event_id=None):
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError("storage.invalid_lease")
        # Most ticks find nothing due. Check under a snapshot so an idle tick
        # never queues for the workspace commit-order lock.
        with writer_snapshot(self.database, scope, project) as conn:
            if not due(conn, scope, project, transition_event_id):
                return None
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project, write=True)
            expired = conn.execute("UPDATE effects SET state='ambiguous',version=version+1 "
                                   "WHERE workspace_id=%s AND id IN (SELECT id FROM effects WHERE project_id=%s "
                                   "AND state='claimed' AND lease_until<=clock_timestamp() "
                                   "ORDER BY source_position,ordinal LIMIT 100) RETURNING *",
                                   (scope.workspace, project)).fetchall()
            for effect in expired:
                append(conn, scope, project, stream=f"effect:{effect['id']}", version=effect["version"],
                       kind="effect.ambiguous", payload={"effect_id": str(effect["id"]),
                                                          "mission_id": effect["mission_id"]})
            row = conn.execute(
                CANDIDATE + "FOR UPDATE OF candidate SKIP LOCKED LIMIT 1",
                _candidate_parameters(conn, scope, project, transition_event_id)).fetchone()
            if row is None:
                return None
            envelope = json.loads(bytes(row["body"]))
            if envelope["kind"] != "mission.transitioned":
                raise StorageError("storage.effect_reconciliation_required")
            token = uuid4()
            claimed = conn.execute("UPDATE effects SET state='claimed',claim_token=%s,attempts=attempts+1,version=version+1,"
                                "lease_until=clock_timestamp()+%s*interval '1 second' "
                                "WHERE workspace_id=%s AND id=%s RETURNING *",
                                (token, lease_seconds, scope.workspace, row["id"])).fetchone()
            append(conn, scope, project, stream=f"effect:{claimed['id']}", version=claimed["version"],
                   kind="effect.claimed", payload={"effect_id": str(claimed["id"]),
                                                   "claim_token": str(token), "mission_id": claimed["mission_id"],
                                                   "lease_until": claimed["lease_until"].isoformat()})
            return {**claimed, "transition_event_id": envelope["payload"]["event_id"],
                    "workflow_version": envelope["payload"]["version"]}

    def renew(self, scope, project, effect_id, token, *, lease_seconds=60):
        """An expired claim cannot be resurrected, even by its former owner."""
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError("storage.invalid_lease")
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project, write=True)
            row = conn.execute(
                "UPDATE effects SET lease_until=clock_timestamp()+%s*interval '1 second' "
                "WHERE workspace_id=%s AND project_id=%s AND id=%s AND claim_token=%s "
                "AND state='claimed' AND lease_until>clock_timestamp() RETURNING *",
                (lease_seconds, scope.workspace, project, effect_id, token)).fetchone()
            if row is None:
                raise StorageError("storage.effect_lease_lost")
            from .effect_history import record_renewal
            record_renewal(conn, scope, project, row)
            return row["lease_until"]

    def delivered(self, scope, project, effect_id, token, receipt_id: str, observation: dict):
        return self._settle(scope, project, effect_id, token, receipt_id, observation, delivered=True)

    def interrupted(self, scope, project, effect_id, token, receipt_id: str, observation: dict):
        """A callback exception cannot establish whether an external action happened."""
        return self._settle(scope, project, effect_id, token, receipt_id, observation, delivered=False)

    def _settle(self, scope, project, effect_id, token, receipt_id, observation, *, delivered):
        if not isinstance(receipt_id, str) or not receipt_id:
            raise ValueError("storage.receipt_required")
        if not isinstance(observation, dict) or not observation:
            raise ValueError("storage.receipt_observation_required")
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project, write=True)
            state = "delivered" if delivered else "ambiguous"
            prior = conn.execute("SELECT * FROM effects WHERE workspace_id=%s "
                                 "AND project_id=%s AND id=%s FOR UPDATE", (scope.workspace, project, effect_id)).fetchone()
            if prior and prior["state"] == state and prior["receipt_id"] == receipt_id and prior["claim_token"] == token:
                receipt = GraphStore(conn, scope, project).require(receipt_id)
                if receipt.payload.get("observation") != observation:
                    raise StorageError("storage.effect_receipt_conflict")
                return receipt
            row = conn.execute("UPDATE effects SET state=%s,receipt_id=%s,version=version+1 "
                               "WHERE workspace_id=%s AND project_id=%s AND id=%s AND claim_token=%s "
                               "AND state='claimed' AND lease_until>clock_timestamp() RETURNING version",
                               (state, receipt_id, scope.workspace, project, effect_id, token)).fetchone()
            if row is None:
                raise StorageError("storage.effect_lease_lost")
            graph = GraphStore(conn, scope, project)
            fact = conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND position=%s",
                                (scope.workspace, prior["source_position"])).fetchone()
            envelope = json.loads(bytes(fact["body"]))
            if envelope["kind"] != "mission.transitioned":
                raise StorageError("storage.effect_reconciliation_required")
            transition = envelope["payload"]
            payload = {"effect": "workflow_effect_delivery" if delivered else "workflow_effect_failure",
                       "intent": prior["effect"], "mission": prior["mission_id"],
                       "effect_id": str(effect_id), "claim_token": str(token),
                       "claim_version": prior["version"], "attempt_count": prior["attempts"],
                       "transition_event": transition["event_id"], "workflow_version": transition["version"],
                       "ordinal": prior["ordinal"], "observation": observation}
            if delivered:
                payload.update(delivered_at=utc_now(), delivery_scope="local_authoritative_effect",
                               result=observation.get("result", observation))
            else:
                payload.update(failed_at=utc_now(), error=observation.get("error"),
                               operator_action="Reconcile the external outcome before choosing recovery.")
            receipt = graph.put_node("Receipt", payload,
                                     {"creator": str(scope.principal), "mission": prior["mission_id"]},
                                     node_id=receipt_id)
            graph.put_edge(receipt_id, transition["event_id"], "receipt_of")
            graph.put_edge(receipt_id, prior["mission_id"], "receipt_of")
            if not delivered:
                attention = graph.put_node("Receipt", {
                    "effect": "state_notification", "channel": "in_app", "mission": prior["mission_id"],
                    "state": "WORKFLOW_EFFECT_FAILED", "transition": str(effect_id),
                    "title": "Review interrupted workflow effect",
                    "body": f"Review receipt {receipt_id} before choosing recovery.",
                    "event_class": "workflow_effect_failed", "action": "Review",
                    "requires_action": True, "queued": False,
                }, {"creator": str(scope.principal), "mission": prior["mission_id"]})
                graph.put_edge(attention.id, prior["mission_id"], "receipt_of")
            append(conn, scope, project, stream=f"effect:{effect_id}", version=row["version"],
                   kind=f"effect.{state}", payload={"effect_id": str(effect_id), "claim_token": str(token),
                                                     "receipt_id": receipt_id, "observation": observation})
            return receipt

    def unresolved(self, scope, project):
        from .cooccurrence_recovery import unresolved
        with self.database.read_snapshot(scope) as conn:
            require_project(conn, scope, project)
            return unresolved(conn, scope, project)
