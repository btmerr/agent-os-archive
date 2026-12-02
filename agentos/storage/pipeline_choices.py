"""Atomic native pipeline recovery cards, answers and execution claims."""

from .query_pages import complete_rows
from agentos.delivery_cards import interruption_copy, pipeline_payload
from agentos.ids import content_digest, utc_now
from agentos.workflow import ObservedEvent
from .database import StorageError
from .delivery_attempts import epoch
from .delivery_decisions import mission_row
from .delivery_settlement import related
from .mission_blockers import set_blocked_in
from .pipeline_restart import require_settled

PAUSED = "Pipeline recovery remains paused by your choice; no stage will run automatically."
REQUESTED = "Agent OS restarted during the pipeline. Choose whether to resume once; nothing has run automatically."


def episode(tx, row):
    count = len(tx.produced_events(row["run_id"], kind="recovery.pipeline_resumed"))
    return f"{row['run_id']}:{row['state']}:{count}"


def current(tx, row):
    stored = mission_row(tx, row["mission_id"], row["run_id"])
    run = tx.require(row["run_id"])
    if (stored["state"] not in {"VERIFYING", "REVIEWING"} or stored["state"] != row["state"]
            or stored["version"] != row["workflow_version"] or run.type != "Run"
            or run.provenance.get("mission") != row["mission_id"]
            or not tx.has_asserted_edge(row["mission_id"], run.id, "executed_as")):
        raise StorageError("storage.pipeline_choice_workflow_changed")
    return stored


def cards(tx, key):
    from .query_documents import literal_clause
    rows = list(complete_rows(tx.conn, "SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
        "AND type='Decision' " + literal_clause(tx.conn, tx.scope, tx.project, 'Decision', 'kind', 'pipeline_recovery')
        + "AND convert_from(payload,'UTF8')::jsonb->>'kind'='pipeline_recovery' "
        "AND convert_from(payload,'UTF8')::jsonb->>'pipeline_episode'=%s ORDER BY source_order",
        (tx.scope.workspace, tx.project, key)))

    return [tx.require(row["id"]) for row in rows]


def require_epoch(tx, expected):
    if type(expected) is not int or epoch(tx)["epoch"] != expected:
        raise StorageError("storage.pipeline_choice_worker_fenced")


def event(tx, run_id, kind, body):
    node = tx.put_node("Event", {"kind": kind, "at": utc_now(), **body}, {"creator": "agentos"})
    tx.put_edge(run_id, node.id, "produced")


def offer(graph, row, *, expected_epoch, observed_at):
    with graph.transaction() as tx:
        require_epoch(tx, expected_epoch)
        current(tx, row)
        key = episode(tx, row)
        previous = cards(tx, key)
        matching = [node for node in previous if node.payload.get("recovery_epoch") == expected_epoch
                    and node.payload.get("workflow_version") == row["workflow_version"]]
        if len(matching) > 1:
            raise StorageError("storage.pipeline_choice_duplicate")
        if matching:
            validate_card(tx, matching[0], row, "defer", expected_epoch, allow_answered=True)
            return matching[0], False
        for old in previous:
            if not related(tx, old.id, "answers", "in"):
                answer = tx.put_node("Answer", {"choice": "withdrawn", "approver": "agentos",
                    "reason": "pipeline recovery binding advanced"}, {"creator": "agentos"})
                tx.put_edge(answer.id, old.id, "answers")
        mission = tx.require(row["mission_id"])
        payload = pipeline_payload(mission, row, episode=key, observed_at=observed_at)
        payload.update(recovery_epoch=expected_epoch, workflow_version=row["workflow_version"])
        decision = tx.put_node("Decision", payload, {"creator": "agentos", "mission": mission.id})
        tx.put_edge(decision.id, mission.id, "decides")
        event(tx, row["run_id"], "pipeline.recovery_requested", {"decision_id": decision.id,
            "stage": row["state"], "episode": key, "automatic_action": False})
        reason = interruption_copy(row["interruption"]) if row.get("interruption") else REQUESTED
        set_blocked_in(tx.conn, tx.scope, tx.project, mission.id, reason, expected_version=row["workflow_version"])
        return decision, True


def ensure_not_deferred(tx, row):
    for card in cards(tx, episode(tx, row)):
        if any(node.type == "Answer" and node.payload.get("choice") == "defer"
               for node in related(tx, card.id, "answers", "in")):
            raise StorageError("storage.pipeline_restart_owner_deferred")


def withdraw_advanced(graph, mission_id, *, expected_epoch):
    with graph.transaction() as tx:
        require_epoch(tx, expected_epoch)
        row = tx.conn.execute("SELECT run_id,state,version FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
            (tx.scope.workspace, tx.project, mission_id)).fetchone()
        if row is None or row["run_id"] is None:
            return
        key = episode(tx, row)
        from .query_documents import literal_clause
        pending = list(complete_rows(tx.conn, "SELECT n.id FROM graph_nodes n WHERE n.workspace_id=%s AND n.project_id=%s "
            "AND n.type='Decision' " + literal_clause(tx.conn, tx.scope, tx.project, 'Decision', 'kind', 'pipeline_recovery', alias='n.')
            + "AND convert_from(n.payload,'UTF8')::jsonb->>'kind'='pipeline_recovery' "
            "AND EXISTS(SELECT 1 FROM graph_edges e WHERE e.workspace_id=n.workspace_id AND e.project_id=n.project_id "
            "AND e.src=n.id AND e.dst=%s AND e.type='decides' AND e.kind='asserted') "
            "AND NOT EXISTS(SELECT 1 FROM graph_edges a WHERE a.workspace_id=n.workspace_id AND a.project_id=n.project_id "
            "AND a.dst=n.id AND a.type='answers' AND a.kind='asserted') ORDER BY n.source_order",
            (tx.scope.workspace, tx.project, mission_id)))

        for item in pending:
            card = tx.require(item["id"])
            if (card.payload.get("pipeline_episode") == key and card.payload.get("recovery_epoch") == expected_epoch
                    and card.payload.get("workflow_version") == row["version"]):
                continue
            response = tx.put_node("Answer", {"choice": "withdrawn", "reason": "withdrawn: episode_advanced",
                "approver": "agentos"}, {"creator": "agentos"})
            tx.put_edge(response.id, card.id, "answers")


def validate_card(tx, decision, row, choice, expected_epoch, *, allow_answered=False):
    require_epoch(tx, expected_epoch)
    current(tx, row)
    card = tx.require(decision.id)
    if (card.type != "Decision" or card.digest != decision.digest or card.payload.get("kind") != "pipeline_recovery"
            or card.payload.get("pipeline_episode") != episode(tx, row)
            or card.payload.get("run_id") != row["run_id"] or card.payload.get("pipeline_stage") != row["state"]
            or type(card.payload.get("recovery_epoch")) is not int or card.payload["recovery_epoch"] != expected_epoch
            or card.payload.get("workflow_version") != row["workflow_version"]
            or [node.id for node in related(tx, card.id, "decides")] != [row["mission_id"]]
            or card.payload.get("options") != ["resume", "defer", "abandon"] or choice not in card.payload["options"]):
        raise StorageError("storage.pipeline_choice_binding_mismatch")
    if not allow_answered and related(tx, card.id, "answers", "in"):
        raise StorageError("storage.pipeline_choice_already_answered")


def answer(graph, decision, row, choice, approver, *, expected_epoch, host):
    with graph.transaction() as tx:
        validate_card(tx, decision, row, choice, expected_epoch)
        if choice == "resume":
            require_settled(tx, row["run_id"])
        from agentos.browser_http import claim_pipeline_choice, record_pipeline_choice
        claim_pipeline_choice(graph, decision, choice)
        response = tx.put_node("Answer", {"choice": choice, "approver": approver,
            "pipeline_episode": decision.payload["pipeline_episode"]}, {"creator": approver})
        tx.put_edge(response.id, decision.id, "answers")
        event(tx, row["run_id"], "pipeline.recovery_answered", {"decision_id": decision.id, "choice": choice, "actor": approver})
        set_blocked_in(tx.conn, tx.scope, tx.project, row["mission_id"], PAUSED if choice == "defer" else None,
                       expected_version=row["workflow_version"])
        if choice == "abandon":
            event(tx, row["run_id"], "pipeline.recovery_abandoned", {"decision_id": decision.id,
                "actor": approver, "reason": "owner abandoned an interrupted pipeline"})
            result = tx.apply_workflow(ObservedEvent(mission_id=row["mission_id"], to_state="FAILED",
                trigger="verification_failed", expected_version=row["workflow_version"], run_id=row["run_id"],
                detail={"abandoned_by": approver, "decision_id": decision.id}))
            record_pipeline_choice(graph, decision, response)
            return result, None
        if choice == "defer":
            record_pipeline_choice(graph, decision, response)
            return None, None
        receipt = tx.put_node("Receipt", {"schema": "agentos.restart-recovery.v1", "effect": "restart_recovery",
            "recovery_key": content_digest({"decision": decision.id, "answer": response.id}),
            "mission": row["mission_id"], "run": row["run_id"], "action": "retry_pipeline",
            "automatic": False, "budget_free": False, "decision_id": decision.id, "answer_id": response.id,
            "host": str(host), "epoch": expected_epoch, "workflow_version": row["workflow_version"]},
            {"creator": approver, "mission": row["mission_id"]})
        tx.put_edge(receipt.id, row["run_id"], "receipt_of")
        record_pipeline_choice(graph, decision, response, receipt)
        return None, receipt
