"""Owner unpark choices commit with the exact retry they authorize."""

from .query_pages import complete_rows
from agentos.delivery_cards import unpark_payload
from agentos.errors import ServiceError
from .database import StorageError
from .delivery_settlement import related
from .pipeline_choices import event, require_epoch


def parked(row):
    return row["state"] in {"FAILED", "RECOVERY_REQUIRED"} and str(row.get("blocked_reason") or "").startswith("parked after fix exhaustion")


def current(tx, row, epoch):
    require_epoch(tx, epoch)
    stored = tx.conn.execute("SELECT state,version,run_id,blocked_reason FROM missions "
        "WHERE workspace_id=%s AND project_id=%s AND id=%s",
        (tx.scope.workspace, tx.project, row["mission_id"])).fetchone()
    if (stored is None or not parked(row) or stored["state"] != row["state"]
            or stored["version"] != row["workflow_version"] or stored["run_id"] != row["run_id"]
            or stored["blocked_reason"] != row["blocked_reason"]):
        raise StorageError("storage.unpark_workflow_changed")
    mission = tx.require(row["mission_id"])
    if mission.type != "Mission":
        raise StorageError("storage.unpark_mission_required")
    return {"run_id": row["run_id"], "workflow_version": row["workflow_version"],
            "recovery_epoch": epoch, "parked_state": row["state"], "mission_digest": mission.digest}


def pending(tx, mission_id):
    from .query_documents import literal_clause
    records = list(complete_rows(tx.conn, "SELECT n.id FROM graph_nodes n WHERE n.workspace_id=%s AND n.project_id=%s "
        "AND n.type='Decision' " + literal_clause(tx.conn, tx.scope, tx.project, 'Decision', 'kind', 'recovery_unpark', alias='n.')
        + "AND convert_from(n.payload,'UTF8')::jsonb->>'kind'='recovery_unpark' "
        "AND EXISTS(SELECT 1 FROM graph_edges e WHERE e.workspace_id=n.workspace_id AND e.project_id=n.project_id "
        "AND e.src=n.id AND e.dst=%s AND e.type='decides' AND e.kind='asserted') "
        "AND NOT EXISTS(SELECT 1 FROM graph_edges a WHERE a.workspace_id=n.workspace_id AND a.project_id=n.project_id "
        "AND a.dst=n.id AND a.type='answers' AND a.kind='asserted') ORDER BY n.source_order",
        (tx.scope.workspace, tx.project, mission_id)))

    return [tx.require(item["id"]) for item in records]


def validate(tx, row, decision, choice, epoch):
    metadata = current(tx, row, epoch)
    card = tx.require(decision.id)
    payload = card.payload
    if (card.type != "Decision" or card.digest != decision.digest or payload.get("kind") != "recovery_unpark"
            or payload.get("mission_id") != row["mission_id"] or payload.get("action") not in {"retry_run", "retry_pipeline"}
            or payload.get("options") != ["unpark", "keep_parked"] or choice not in payload["options"]
            or type(payload.get("workflow_version")) is not int or type(payload.get("recovery_epoch")) is not int
            or payload.get("parked_reason") != row["blocked_reason"]
            or any(payload.get(key) != value for key, value in metadata.items())
            or [node.id for node in related(tx, card.id, "decides")] != [row["mission_id"]]):
        raise StorageError("storage.unpark_card_binding_mismatch")
    if related(tx, card.id, "answers", "in"):
        raise StorageError("storage.unpark_already_answered")
    return card


def offer(service, row, action):
    if action not in {"retry_run", "retry_pipeline"}:
        raise ServiceError("recovery_unpark.action_invalid", action)
    with service.graph.transaction() as tx:
        metadata = current(tx, row, service.registry.epoch)
        previous = pending(tx, row["mission_id"])
        if any(card.payload.get("mission_id") != row["mission_id"]
               or [node.id for node in related(tx, card.id, "decides")] != [row["mission_id"]] for card in previous):
            raise StorageError("storage.unpark_card_binding_mismatch")
        matches = [card for card in previous if all(card.payload.get(key) == value for key, value in metadata.items())
                   and card.payload.get("parked_reason") == row["blocked_reason"]]
        if len(matches) > 1:
            raise StorageError("storage.unpark_duplicate_cards")
        if matches:
            validate(tx, row, matches[0], "unpark", service.registry.epoch)
        for old in previous:
            if old not in matches:
                answer = tx.put_node("Answer", {"choice": "withdrawn", "approver": "agentos",
                    "reason": "unpark binding advanced"}, {"creator": "agentos"})
                tx.put_edge(answer.id, old.id, "answers")
        if matches:
            return matches[0], False
        payload = unpark_payload(tx.require(row["mission_id"]), row, action)
        decision = tx.put_node("Decision", {**payload, **metadata}, {"creator": "agentos", "mission": row["mission_id"]})
        tx.put_edge(decision.id, row["mission_id"], "decides")
        event(tx, row["mission_id"], "recovery.unpark_requested", {"decision_id": decision.id, "action": action})
        return decision, True


def request(service, row, action):
    decision, created = offer(service, row, action)
    if created:
        try:
            service.notifier.notify(decision)
        except Exception:
            pass  # Delivery failure does not remove the recorded choice.
    return {"mission_id": row["mission_id"], "decision_id": decision.id,
        "requested_action": decision.payload["action"],
        "outcome": "decision_requested" if created else "decision_already_recorded"}


def consume(tx, service, row, decision, approver, *, action, choice="unpark"):
    card = validate(tx, row, decision, choice, service.registry.epoch)
    if action != card.payload["action"]:
        raise StorageError("storage.unpark_action_mismatch")
    answer = tx.put_node("Answer", {"choice": choice, "approver": approver,
        "mission_id": row["mission_id"], "action": action}, {"creator": approver})
    tx.put_edge(answer.id, card.id, "answers")
    body = {"decision_id": card.id, "actor": approver, "action": action}
    if choice == "unpark":
        body.update(reason=f"{approver} unparked this Build and requested one {action} attempt.",
                    superseded_park_reason=row["blocked_reason"])
    event(tx, row["mission_id"], "recovery.unparked" if choice == "unpark" else "recovery.unpark_declined", body)
    return answer


def answer(service, *, decision, mission_id, choice, approver):
    if not mission_id:
        raise ServiceError("recovery_unpark.mission_missing")
    row = service._mission_row(mission_id)
    with service.graph.transaction() as tx:
        card = validate(tx, row, decision, choice, service.registry.epoch)
        if choice == "keep_parked":
            consume(tx, service, row, card, approver, action=card.payload["action"], choice=choice)
    if choice == "unpark":
        from .run_retry import retry
        result = retry(service, mission_id, pipeline_row=row if card.payload["action"] == "retry_pipeline" else None,
                       unpark=(card, approver))
    else:
        result = service.show(mission_id)
    try:
        service._record_decision_memory(card, choice, approver)
    except Exception:
        pass  # Answer and retry authority are already durable.
    return result
