"""Record changed-head owner decisions and their close-out atomically."""

import json
import re

from agentos.delivery_cards import mismatch_payload
from agentos.ids import utc_now
from agentos.workflow import WorkflowCommand
from .database import StorageError
from .delivery_settlement import binding, record_binding, related, withdraw


def mission_row(tx, mission_id, run_id):
    row = tx.conn.execute("SELECT state,version,run_id,source_position FROM missions "
        "WHERE workspace_id=%s AND project_id=%s AND id=%s",
        (tx.scope.workspace, tx.project, mission_id)).fetchone()
    if row is None or row["run_id"] != run_id:
        raise StorageError("storage.delivery_binding_mismatch")
    return row


def decision_binding(tx, decision, mission_id, run, pr):
    targets = related(tx, decision.id, "decides")
    payload = decision.payload
    if (decision.type != "Decision" or payload.get("kind") != "merged_head_mismatch"
            or payload.get("options") != ["supersede"]
            or len(targets) != 1 or targets[0].id != mission_id
            or payload.get("run_id") != run.id
            or payload.get("recorded_head") != pr.payload.get("head_commit")
            or payload.get("pr_url") != pr.payload.get("url")
            or not isinstance(payload.get("observed_head"), str) or not payload["observed_head"]
            or payload.get("delivery_episode") != f"{run.id}:{pr.payload['head_commit']}:{payload['observed_head']}"):
        raise StorageError("storage.delivery_decision_binding_mismatch")


def offer_mismatch(graph, mission_id, run_id, record, *, reviewed_head, observed_head, parked_state=None):
    with graph.transaction() as tx:
        mission, run, pr = record_binding(tx, run_id, record)
        row = mission_row(tx, mission_id, run_id)
        if (mission.id != mission_id or row["state"] not in {"DRAFT_READY", "RECOMPOSE_BLOCKED", "FAILED"}
                or (parked_state is not None and parked_state != row["state"])
                or not isinstance(observed_head, str) or not observed_head):
            raise StorageError("storage.delivery_binding_mismatch")
        payload = mismatch_payload(mission, run, record, reviewed_head=reviewed_head,
                                   observed_head=observed_head, parked_state=parked_state)
        from .query_documents import literal_clause
        prior = tx.conn.execute("SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
            "AND type='Decision' " + literal_clause(tx.conn, tx.scope, tx.project, 'Decision', 'kind', 'merged_head_mismatch')
            + "AND convert_from(payload,'UTF8')::jsonb->>'kind'='merged_head_mismatch' "
            "AND convert_from(payload,'UTF8')::jsonb->>'delivery_episode'=%s ORDER BY created_at DESC,id DESC LIMIT 1",
            (tx.scope.workspace, tx.project, payload["delivery_episode"])).fetchone()
        if prior:
            decision = tx.require(prior["id"])
            decision_binding(tx, decision, mission_id, run, pr)
            return decision, False
        decision = tx.put_node("Decision", payload, {"creator": "agentos", "mission": mission_id})
        tx.put_edge(decision.id, mission_id, "decides")
        event = tx.put_node("Event", {"kind": "delivery.merged_head_mismatch_requested", "at": utc_now(),
            "decision_id": decision.id, "episode": payload["delivery_episode"],
            "observed_head": observed_head, "automatic_action": False}, {"creator": "agentos"})
        tx.put_edge(run_id, event.id, "produced")
        return decision, True


def settling_answers(decision, answers):
    """The answers that settle a card, as (edge, node) pairs.

    A withdrawal records that the owner was no longer needed; it never settles
    the changed-head close-out, so a merged_head_mismatch card stays
    answerable with its one settling choice.
    """
    if decision.payload.get("kind") != "merged_head_mismatch":
        return list(answers)
    return [pair for pair in answers if pair[1].payload.get("choice") != "withdrawn"]


def resolve_mismatch(graph, decision, mission_id, *, normalized_url, choice=None, approver=None):
    with graph.transaction() as tx:
        recorded = tx.require(decision.id)
        if recorded.digest != decision.digest:
            raise StorageError("storage.delivery_decision_binding_mismatch")
        mission, run, pr = binding(tx, str(recorded.payload.get("run_id") or ""))
        if mission.id != mission_id:
            raise StorageError("storage.delivery_binding_mismatch")
        decision_binding(tx, recorded, mission_id, run, pr)
        if (not isinstance(normalized_url, str)
                or re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*", normalized_url) is None
                or recorded.payload["pr_url"].strip().removesuffix("/") != normalized_url):
            raise StorageError("storage.delivery_decision_binding_mismatch")
        row = mission_row(tx, mission_id, run.id)
        answers = [node for node in related(tx, decision.id, "answers", "in")
                   if not (node.type == "Answer" and node.payload.get("choice") == "withdrawn")]
        if (len(answers) > 1 or (answers and (answers[0].type != "Answer"
                or answers[0].payload.get("choice") != "supersede"
                or answers[0].payload.get("superseded_by") != normalized_url
                or len(related(tx, answers[0].id, "answers")) != 1))):
            raise StorageError("storage.delivery_answer_binding_mismatch")
        if choice not in (None, "supersede") or (not answers and choice is None):
            raise StorageError("storage.delivery_answer_required")
        if row["state"] == "CANCELLED" and answers:
            settled = tx.conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s "
                "AND stream=%s AND kind='mission.transitioned' ORDER BY version DESC LIMIT 1",
                (tx.scope.workspace, tx.project, f"mission:{mission_id}")).fetchone()
            if settled and json.loads(settled["body"])["payload"].get("detail", {}).get("superseded_by") == normalized_url:
                return None
        if row["state"] not in {"DRAFT_READY", "RECOMPOSE_BLOCKED", "FAILED"}:
            raise StorageError("storage.delivery_state_changed")
        if not answers:
            answer = tx.put_node("Answer", {"choice": choice, "approver": approver,
                "superseded_by": normalized_url}, {"creator": approver})
            tx.put_edge(answer.id, decision.id, "answers")
        note = f"merged pull request head changed: {normalized_url}"
        detail = {"superseded_by": normalized_url, "close_out": "referenced_supersession",
                  "respin_cause": "base_moved", "respin_note": note}
        parked = row["state"] != "DRAFT_READY"
        if parked:
            detail["reason"] = note
        result = tx.apply_workflow(WorkflowCommand(mission_id=mission_id, to_state="CANCELLED", trigger="cancel",
            expected_version=row["version"], detail=detail, blocked=note if parked else None,
            actor=answers[0].payload.get("approver") if answers else approver))
        withdraw(tx, mission_id, note if parked else f"superseded by {normalized_url}")
        return result
