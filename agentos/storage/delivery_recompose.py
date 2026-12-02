"""Park a twice-failed native composition with durable owner attention."""

import json
import re

from agentos import corrective_replan, policy
from agentos.workflow import ObservedEvent
from .database import StorageError
from .delivery_attempts import created_at
from .delivery_decisions import mission_row
from .delivery_gates import current, receipts, should_offer
from .delivery_settlement import record_binding, related


def failed_pair(tx, run, pr, gate):
    recorded = sorted(receipts(tx, run.id, pr), key=lambda node: created_at(tx, node.id))
    pair = recorded[-2:]
    if len(pair) != 2:
        raise StorageError("storage.delivery_recompose_evidence_required")
    for attempt, proof in enumerate(pair, 1):
        payload = proof.payload
        if (type(payload.get("attempt")) is not int or payload["attempt"] != attempt
                or payload.get("candidate") != pr.payload["head_commit"]
                or re.fullmatch(r"[0-9a-fA-F]{40}", str(payload.get("base") or "")) is None
                or payload.get("disposition") not in {"verification_failed", "stale_inputs"}):
            raise StorageError("storage.delivery_recompose_evidence_required")
    # reverify_wait is the retry's own host-load record, not gate evidence.
    evidence = {key: value for key, value in pair[-1].payload.items()
                if key not in {"effect", "run", "url", "delegated_by", "attempt", "reverify_wait"}}
    if evidence != gate:
        raise StorageError("storage.delivery_recompose_evidence_required")
    return pair


def park(graph, mission_id, run, pr, record, gate, *, why, detail, card_payload, reraise):
    with graph.transaction() as tx:
        mission, recorded_run, _ = record_binding(tx, run.id, record)
        current(tx, run.id, pr)
        if mission.id != mission_id or recorded_run.digest != run.digest:
            raise StorageError("storage.delivery_binding_mismatch")
        row = mission_row(tx, mission_id, run.id)
        pair = failed_pair(tx, run, pr, gate)
        transition = tx.conn.execute("SELECT position,body FROM journal WHERE workspace_id=%s AND project_id=%s "
            "AND stream=%s AND kind='mission.transitioned' ORDER BY version DESC LIMIT 1",
            (tx.scope.workspace, tx.project, f"mission:{mission_id}")).fetchone()
        prior = json.loads(transition["body"])["payload"] if transition else {}
        if (row["state"] == "RECOMPOSE_BLOCKED" and prior.get("detail", {}).get("recompose_receipts")
                == [proof.id for proof in pair]):
            return None, None
        if (row["state"] != "DRAFT_READY" or transition is None
                or created_at(tx, pair[0].id) <= transition["position"]):
            raise StorageError("storage.delivery_recompose_evidence_stale")
        result = tx.apply_workflow(ObservedEvent(mission_id=mission_id, to_state="RECOMPOSE_BLOCKED",
            trigger="verification_failed", expected_version=row["version"], run_id=run.id, blocked=why[:2000],
            detail={**detail, "recompose_receipts": [proof.id for proof in pair]}))
        card = None
        if should_offer(tx, record.url, reraise=reraise):
            card = tx.put_node("Decision", card_payload, {"creator": "agentos", "mission": mission_id})
            tx.put_edge(card.id, mission_id, "decides")
        return result, card


def record(service, mission_id, run, pr, record, gate, *, why, detail, card_payload):
    result, card = park(service.graph, mission_id, run, pr, record, gate, why=why, detail=detail,
                        card_payload=card_payload, reraise=policy.get_bool("cards.reraise_blocked"))
    if result is None:
        return
    service._run_effects(result)
    service._withdraw_advanced_pipeline_recovery_decisions(mission_id)
    failure_text = "\n".join(str(value or "") for value in (
        why, gate.get("verification_stdout_tail"), gate.get("verification_stderr_tail"), gate.get("reason")))
    # Keep a durable fallback if planning fails or this worker stops. A
    # successful existing supersession flow withdraws it with the old cards.
    if corrective_replan.attempt(service, mission_id, failure_text) is not None or card is None:
        return
    with service.graph.transaction() as tx:
        row = mission_row(tx, mission_id, run.id)
        pending = row["state"] == "RECOMPOSE_BLOCKED" and not related(tx, card.id, "answers", "in")
    if pending:
        service.notifier.notify(card)
