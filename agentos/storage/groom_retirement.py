"""Commit a recorded grooming choice and its Idea retirement atomically."""

import json

from agentos.errors import ServiceError
from agentos.queue_groom import suggestion_key
from .database import StorageError
from .ideas import decision_targets, retire_current, lifecycle, active_job, planning_conversation, repository_root


def answer(graph, decision, choice, approver):
    with graph.transaction() as tx:
        recorded = tx.require(decision.id)
        payload = recorded.payload
        idea_id = str(payload.get("idea_id") or "")
        if (recorded.type != "Decision" or recorded.digest != decision.digest
                or payload.get("kind") != "queue_groom_retirement" or not idea_id
                or choice not in {"keep", "retire"} or choice not in (payload.get("options") or [])):
            raise StorageError("storage.groom_decision_binding_mismatch")
        if decision_targets(tx, decision.id, "answers", "in"):
            raise ServiceError("decision.already_answered", decision.id)
        targets = decision_targets(tx, decision.id, "decides", "out")
        if len(targets) != 1 or targets[0].id != idea_id or targets[0].type != "Idea":
            raise StorageError("storage.groom_decision_binding_mismatch")
        result = {"decision_id": decision.id, "choice": choice, "idea_id": idea_id}
        if choice == "retire":
            head, _ = lifecycle(tx, idea_id)
            if head.payload.get("status") == "retired":
                result["retired"] = None
            else:
                reason = (f"owner-confirmed retirement from queue grooming suggestion {decision.id}: "
                          f"origin/main authority {payload.get('authority_sha')}; evidence "
                          + json.dumps(payload.get("evidence") or [], sort_keys=True))
                result["retired"] = retire_current(tx, idea_id, reason, actor=approver, expected_head=idea_id,
                    reject_conversation=True, evidence=payload.get("evidence"), authority_sha=payload.get("authority_sha"))
        written = tx.put_node("Answer", {"choice": choice, "approver": approver,
                                       "suggestion_key": payload.get("suggestion_key")}, {"creator": approver})
        tx.put_edge(written.id, decision.id, "answers")
        return result


def _batch_candidates(tx, decision, same_repository):
    candidates = decision.payload.get("candidates") or []
    if not 2 <= len(candidates) <= 1000 or any(not isinstance(item, dict) for item in candidates):
        raise ServiceError("queue_groom_retirement_batch.cohort_invalid")
    ids = [str(item.get("idea_id") or "") for item in candidates]
    if not all(ids) or len(set(ids)) != len(ids):
        raise ServiceError("queue_groom_retirement_batch.cohort_invalid")
    targets = decision_targets(tx, decision.id, "decides", "out")
    if len(targets) != len(ids) or {node.id for node in targets if node.type == "Idea"} != set(ids):
        raise ServiceError("queue_groom_retirement_batch.stale_cohort")
    recorded_root = decision.payload.get("repo_root")
    if not isinstance(recorded_root, str) or not recorded_root.strip():
        raise ServiceError("queue_groom_retirement_batch.stale_cohort")
    for item, idea_id in zip(candidates, ids):
        if item.get("outcome_fingerprint") != suggestion_key(idea_id, item.get("evidence") or []):
            raise ServiceError("queue_groom_retirement_batch.stale_cohort")
        head, lifecycle_ids = lifecycle(tx, idea_id)
        root = repository_root(head)
        if (head.id != idea_id or head.payload.get("status") != "queued" or not root
                or not same_repository(recorded_root, root) or active_job(tx, lifecycle_ids)
                or planning_conversation(tx, lifecycle_ids)):
            raise ServiceError("queue_groom_retirement_batch.stale_cohort")
    return candidates


def answer_batch(graph, decision, choice, approver, *, same_repository):
    with graph.transaction() as tx:
        recorded = tx.require(decision.id)
        if (recorded.type != "Decision" or recorded.digest != decision.digest
                or recorded.payload.get("kind") != "queue_groom_retirement_batch"
                or choice not in {"keep_all", "retire_all"} or choice not in (recorded.payload.get("options") or [])):
            raise StorageError("storage.groom_decision_binding_mismatch")
        if decision_targets(tx, decision.id, "answers", "in"):
            raise ServiceError("decision.already_answered", decision.id)
        candidates = _batch_candidates(tx, recorded, same_repository)
        results = []
        for item in candidates:
            result = {"idea_id": item["idea_id"], "outcome_fingerprint": item["outcome_fingerprint"], "result": "kept"}
            if choice == "retire_all":
                reason = (f"owner-confirmed atomic retirement from queue-groom batch {decision.id}; "
                          f"outcome fingerprint {item['outcome_fingerprint']}; match type {item.get('match_type')}; "
                          f"origin/main authority {item.get('authority_sha')}; evidence "
                          + json.dumps(item.get("evidence") or [], sort_keys=True))
                retired = retire_current(tx, item["idea_id"], reason, actor=approver, expected_head=item["idea_id"],
                    reject_conversation=True, evidence=item.get("evidence"), authority_sha=item.get("authority_sha"))
                result |= {"result": "retired", "retired_idea_id": retired["id"]}
            results.append(result)
        written = tx.put_node("Answer", {"choice": choice, "approver": approver,
            "batch_key": recorded.payload.get("batch_key"), "candidate_results": results}, {"creator": approver})
        tx.put_edge(written.id, decision.id, "answers")
        return {"decision_id": decision.id, "answer_id": written.id, "choice": choice, "candidate_results": results}
