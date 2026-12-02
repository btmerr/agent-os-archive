"""Fresh main-ref evidence before clearing an uncertain composed delivery."""

import re

from .database import StorageError
from .delivery_repository import catalog_fields, observed_fields
from .delivery_settlement import binding, related


def record_observation(graph, mission_id, inputs, *, repository, expected_epoch):
    """Record a read under its captured worker epoch; never execute or retry."""
    from .delivery_attempts import latest, epoch

    with graph.transaction() as tx:
        current = latest(tx, mission_id)
        fence = epoch(tx)
        if type(expected_epoch) is not int or expected_epoch != fence["epoch"]:
            raise StorageError("storage.delivery_worker_fenced")
        if current is None or current["payload"]["phase"] != "issued":
            raise StorageError("storage.delivery_issued_proof_required")
        body = current["payload"]
        mission, run, pr = binding(tx, body["run_id"])
        if mission.id != mission_id or pr.id != body["pr_id"] or pr.digest != body["pr_digest"]:
            raise StorageError("storage.delivery_binding_mismatch")
        if (set(inputs) != {"base", "candidate", "prospective", "prospective_in_main"}
                or inputs["candidate"] != body["reviewed_head"]
                or inputs["prospective"] != tx.require(body["gate_id"]).payload.get("prospective")
                or type(inputs["prospective_in_main"]) is not bool
                or any(re.fullmatch(r"[0-9a-fA-F]{40}", str(inputs[field])) is None
                       for field in ("base", "prospective"))):
            raise StorageError("storage.delivery_inputs_invalid")
        identity = observed_fields(tx, pr, repository)
        observation = tx.put_node("Event", {"kind": "delivery.main_recovery_observed", "run": run.id,
            "pr_id": pr.id, "attempt_id": body["attempt_id"], "gate_id": body["gate_id"],
            "epoch": fence["epoch"], **inputs, **identity, "read_only": True}, {"creator": str(tx.scope.principal)})
        tx.put_edge(run.id, observation.id, "produced")
        return observation


def observe_quiet_main(graph, mission_id, remote, record, *, expected_epoch):
    """Read main once an issued prospective call's lease is long expired.

    Records nothing when the attempt is not such a call or a read fails, and
    reuses the latest accepted observation of the same facts under this epoch.
    """
    from . import delivery_attempts as attempts

    with graph.transaction() as tx:
        current = attempts.latest(tx, mission_id)
        body = current["payload"] if current else None
        prospective = (tx.require(body["gate_id"]).payload.get("prospective")
                       if body and body["phase"] == "issued" else None)
        if (body is None or body["phase"] != "issued"
                or prospective is None
                or not tx.conn.execute("SELECT clock_timestamp()>=%s::timestamptz+%s AS quiet",
                    (body["lease_until"], attempts.QUIESCENT_AFTER_LEASE)).fetchone()["quiet"]):
            return None
    try:
        inputs = remote.resolve_merge_inputs(record)
        contained = remote.observe_main_contains_commit(record, inputs["base"], prospective)
        if type(contained) is not bool:
            return None
        inputs = {**inputs, "prospective": prospective, "prospective_in_main": contained}
        repository = remote.observe_repository_identity(record)
    except Exception:
        return None
    with graph.transaction() as tx:
        prior = latest_observation(tx, body["attempt_id"])
        if (prior is not None and all(prior.payload.get(key) == value for key, value in inputs.items())
                and type(prior.payload.get("prospective_in_main")) is bool
                and prior.payload.get("epoch") == expected_epoch
                and attempts.quiescent(tx, body, attempts.created_at(tx, prior.id))):
            return prior
    return record_observation(graph, mission_id, inputs, repository=repository, expected_epoch=expected_epoch)


def observe_quiet_main_locked(graph, mission_id, remote, record, merge_lock, *, expected_epoch):
    """Collect quiet-main evidence only when the repository is free to read."""
    if not merge_lock.acquire(blocking=False):
        return None
    try:
        return observe_quiet_main(graph, mission_id, remote, record, expected_epoch=expected_epoch)
    finally:
        merge_lock.release()


def latest_observation(tx, attempt_id):
    from .query_documents import literal_clause
    row = tx.conn.execute("SELECT n.id FROM graph_nodes n JOIN journal j ON j.workspace_id=n.workspace_id "
        "AND j.project_id=n.project_id AND j.stream='node:'||n.id AND j.kind='graph.node_created' "
        "WHERE n.workspace_id=%s AND n.project_id=%s AND n.type='Event' "
        + literal_clause(tx.conn, tx.scope, tx.project, 'Event', 'kind', 'delivery.main_recovery_observed', alias='n.')
        + "AND convert_from(n.payload,'UTF8')::jsonb->>'kind'='delivery.main_recovery_observed' "
        "AND convert_from(n.payload,'UTF8')::jsonb->>'attempt_id'=%s ORDER BY j.position DESC LIMIT 1",
        (tx.scope.workspace, tx.project, attempt_id)).fetchone()
    return tx.require(row["id"]) if row else None


def require_unperformed(tx, current, run, pr):
    """PR OPEN/CLOSED alone cannot disprove a completed prospective main push."""
    from .delivery_attempts import created_at, epoch, quiescent

    body = current["payload"]
    gate = tx.require(body["gate_id"])
    if gate.payload.get("prospective") is None:
        return
    targets = related(tx, gate.id, "receipt_of")
    if (gate.type != "Receipt" or gate.payload.get("effect") != "prospective_merge_gate"
            or gate.payload.get("run") != run.id or gate.payload.get("candidate") != body["reviewed_head"]
            or gate.payload.get("disposition") != "green" or len(targets) != 1 or targets[0].id != pr.id
            or gate.payload.get("prospective") == gate.payload.get("base")
            or any(re.fullmatch(r"[0-9a-fA-F]{40}", str(gate.payload.get(field) or "")) is None
                   for field in ("base", "prospective"))):
        raise StorageError("storage.delivery_gate_binding_mismatch")
    proof = latest_observation(tx, body["attempt_id"])
    if proof is None:
        raise StorageError("storage.delivery_main_reconciliation_required")
    fence = epoch(tx)
    expected = {"kind": "delivery.main_recovery_observed", "run": run.id, "pr_id": pr.id,
        "attempt_id": body["attempt_id"], "gate_id": body["gate_id"], "epoch": fence["epoch"],
        "base": proof.payload.get("base"), "candidate": body["reviewed_head"],
        "prospective": gate.payload["prospective"], "prospective_in_main": proof.payload.get("prospective_in_main"),
        **catalog_fields(tx, pr), "read_only": True}
    producers = related(tx, proof.id, "produced", "in")
    if (proof.payload != expected or type(proof.payload["epoch"]) is not int or proof.payload["read_only"] is not True
            or type(proof.payload.get("prospective_in_main")) is not bool
            or re.fullmatch(r"[0-9a-fA-F]{40}", str(proof.payload.get("base"))) is None
            or (proof.payload["base"] != gate.payload["base"] and proof.payload["prospective_in_main"] is not False)
            or len(producers) != 1 or producers[0].id != run.id
            or not quiescent(tx, body, created_at(tx, proof.id))):
        raise StorageError("storage.delivery_main_reconciliation_required")
