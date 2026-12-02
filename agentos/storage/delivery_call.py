"""Renew a reserved native call and record a trusted pre-mutation refusal."""

from datetime import datetime, timedelta

from agentos.runner.deliver import DeliveryPreflightRefused
from . import delivery_attempts as attempts
from .database import StorageError
from .delivery_settlement import record_binding


def renew(graph, claim, *, lease_seconds):
    if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
        raise ValueError("storage.invalid_delivery_lease")
    with graph.transaction() as tx:
        current, _, _ = attempts.held(tx, claim, phase="reserved")
        now = tx.conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        until = now + timedelta(seconds=lease_seconds)
        if until <= datetime.fromisoformat(current["payload"]["lease_until"]):
            return current
        return attempts.record(tx, current, {**current["payload"], "lease_until": until.isoformat()})


def refuse(graph, claim, refusal):
    if not isinstance(refusal, DeliveryPreflightRefused):
        raise StorageError("storage.delivery_definite_refusal_required")
    with graph.transaction() as tx:
        current, run, pr = attempts.held(tx, claim, phase="issued")
        record_binding(tx, run.id, refusal.record)
        gate = tx.require(current["payload"]["gate_id"])
        if gate.payload.get("prospective") != refusal.prospective or gate.payload.get("base") != refusal.expected_base:
            raise StorageError("storage.delivery_refusal_binding_mismatch")
        proof = tx.put_node("Receipt", {"effect": "delivery_preflight_refused", "run": run.id,
            "url": refusal.record.url, "attempt_id": current["payload"]["attempt_id"], "gate_id": gate.id,
            "reason": refusal.code, "base": refusal.expected_base, "candidate": refusal.record.head_commit,
            "prospective": refusal.prospective, "provider_mutation_invoked": False}, {"creator": str(tx.scope.principal)})
        tx.put_edge(proof.id, pr.id, "receipt_of")
        return attempts.record(tx, current, {**current["payload"], "phase": "aborted", "observation_id": proof.id})
