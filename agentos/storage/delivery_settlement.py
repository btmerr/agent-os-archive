"""Bind native delivery observations and terminal state to the exact Run/PR."""

import re

from agentos.ids import utc_now
from agentos.workflow import ObservedEvent
from .database import StorageError
from .graph import project_neighbors
from .ideas import require_complete, require_project_edges


def has_merge_commit(receipt):
    """A failed merge attempt is not evidence of a completed merge."""
    return receipt is not None and bool(receipt.payload.get("sha"))


def related(tx, identity, relation, direction="out"):
    require_project_edges(tx.conn, tx.scope, tx.project, "storage.delivery_project_mismatch",
                          anchor=(identity, relation, direction))
    return [node for _, node in project_neighbors(tx.conn, tx.scope, tx.project, identity,
                                                 edge_type=relation, direction=direction)]


def binding(tx, run_id):
    require_complete(tx)
    run = tx.require(run_id)
    missions = related(tx, run_id, "executed_as", "in")
    pulls = related(tx, run_id, "delivered_as")
    if (run.type != "Run" or len(missions) != 1 or missions[0].type != "Mission"
            or run.provenance.get("mission") != missions[0].id
            or len(pulls) != 1 or pulls[0].type != "PullRequest"):
        raise StorageError("storage.delivery_binding_mismatch")
    return missions[0], run, pulls[0]


def record_binding(tx, run_id, record):
    mission, run, pr = binding(tx, run_id)
    if any(pr.payload[key] != value for key, value in {
            "number": record.number, "repository": record.repository, "url": record.url,
            "head_commit": record.head_commit, "head_branch": record.head_branch}.items()):
        raise StorageError("storage.delivery_binding_mismatch")
    return mission, run, pr


def record_observation(graph, run_id, record, detail):
    from . import delivery_attempts as attempts
    with graph.transaction() as tx:
        mission, _, _ = record_binding(tx, run_id, record)
        prior = [node for node in related(tx, run_id, "produced") if node.type == "Event"
                 and node.payload.get("kind") == "delivery.pull_request_observed"]
        latest = max(prior, key=lambda node: (node.created_at, node.id), default=None)
        event = None
        if (latest is not None and attempts.created_at(tx, latest.id) > attempts.epoch(tx)["source_position"]
                and all(latest.payload.get(key) == value for key, value in detail.items())):
            attempt = attempts.latest(tx, mission.id) if detail.get("pull_request_state") == "OPEN" else None
            if not (attempt and attempt["payload"]["phase"] == "issued"
                    and attempts.lease_quiet(tx, attempt["payload"])
                    and not attempts.quiescent(tx, attempt["payload"], attempts.created_at(tx, latest.id))):
                event = latest
        if event is None:
            event = tx.put_node("Event", {"kind": "delivery.pull_request_observed", "at": utc_now(), **detail},
                                {"creator": "agentos"})
            tx.put_edge(run_id, event.id, "produced")
    # A committed, exact-head unmerged OPEN read settles an attempt whose lease
    # expired QUIESCENT_AFTER_LEASE ago; any other attempt stays as it was.
    if detail.get("pull_request_state") == "OPEN":
        attempts.settle_quiet_open(graph, mission.id, event)
    return event


def withdraw(tx, mission_id, reason):
    for decision in related(tx, mission_id, "decides", "in"):
        if decision.type != "Decision":
            continue
        targets = related(tx, decision.id, "decides")
        if len(targets) != 1 or targets[0].id != mission_id:
            raise StorageError("storage.delivery_decision_binding_mismatch")
        if related(tx, decision.id, "answers", "in"):
            continue
        answer = tx.put_node("Answer", {"choice": "withdrawn", "reason": reason, "approver": "agentos"}, {"creator": "agentos"})
        tx.put_edge(answer.id, decision.id, "answers")


def receipt_detail(tx, proof, pr, *, closed):
    targets = related(tx, proof.id, "receipt_of")
    if len(targets) != 1 or targets[0].id != pr.id:
        raise StorageError("storage.delivery_receipt_binding_mismatch")
    return completion_detail(proof.payload, pr, closed=closed, receipt_id=proof.id)


def completion_detail(payload, pr, *, closed, receipt_id=None):
    if re.fullmatch(r"[0-9a-fA-F]{40}", str(pr.payload.get("head_commit") or "")) is None:
        raise StorageError("storage.delivery_receipt_binding_mismatch")
    if any(payload.get(key) is not None and payload[key] != pr.payload.get(key)
           for key in ("url", "repository", "number")):
        raise StorageError("storage.delivery_receipt_binding_mismatch")
    if closed:
        if (payload.get("merged") is not False or payload.get("pull_request_state") != "CLOSED"
                or payload.get("head_commit") != pr.payload.get("head_commit")):
            raise StorageError("storage.delivery_receipt_binding_mismatch")
        return {"close_out": "closed_unmerged", "closure_receipt": receipt_id,
                "url": payload.get("url"), "head_commit": payload.get("head_commit")}
    if re.fullmatch(r"[0-9a-fA-F]{40}", str(payload.get("sha") or "")) is None:
        raise StorageError("storage.delivery_receipt_binding_mismatch")
    if payload.get("head_commit") is not None and payload["head_commit"] != pr.payload.get("head_commit"):
        raise StorageError("storage.delivery_receipt_binding_mismatch")
    detail = {"close_out": "merged", "sha": payload["sha"]}
    if payload.get("url"):
        detail["url"] = payload["url"]
    return detail


def record_completion(graph, run_id, record, payload, *, event=None):
    """Append the observed outcome and its causal Event together, once."""
    if payload.get("run") != run_id or payload.get("effect") not in {"merge", "pull_request_closed"}:
        raise StorageError("storage.delivery_receipt_binding_mismatch")
    with graph.transaction() as tx:
        mission, _, pr = record_binding(tx, run_id, record)
        completion_detail(payload, pr, closed=payload["effect"] == "pull_request_closed")
        receipts = [node for node in related(tx, pr.id, "receipt_of", "in") if node.type == "Receipt"
                    and node.payload.get("run") == run_id
                    and (node.payload.get("effect") != "merge" or has_merge_commit(node))]
        # Already-recorded merge evidence outranks a competing closure read.
        effects = ("merge", "pull_request_closed") if payload["effect"] == "pull_request_closed" else ("merge",)
        for effect in effects:
            candidates = [node for node in receipts if node.payload.get("effect") == effect]
            if candidates:
                proof = max(candidates, key=lambda node: (node.created_at, node.id))
                receipt_detail(tx, proof, pr, closed=effect == "pull_request_closed")
                if effect == payload["effect"] == "merge" and proof.payload["sha"] != payload["sha"]:
                    raise StorageError("storage.delivery_receipt_conflict")
                reconcile_attempt(tx, mission.id, proof)
                return proof
        proof = tx.put_node("Receipt", payload, {"creator": "agentos"})
        tx.put_edge(proof.id, pr.id, "receipt_of")
        receipt_detail(tx, proof, pr, closed=payload["effect"] == "pull_request_closed")
        if event is not None:
            kind, detail = event
            fact = tx.put_node("Event", {"kind": kind, "at": utc_now(), **detail}, {"creator": "agentos"})
            tx.put_edge(run_id, fact.id, "produced")
        reconcile_attempt(tx, mission.id, proof)
        return proof


def reconcile_attempt(tx, mission_id, proof):
    from .delivery_attempts import latest, reconcile_in, TERMINAL
    attempt = latest(tx, mission_id)
    if attempt and attempt["payload"]["phase"] not in TERMINAL:
        reconcile_in(tx, mission_id, proof)


def finalize(graph, mission_id, *, receipt=None, closed=False):
    with graph.transaction() as tx:
        row = tx.conn.execute("SELECT state,version,run_id FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                              (tx.scope.workspace, tx.project, mission_id)).fetchone()
        if row is None:
            raise StorageError("storage.mission_unavailable")
        if row["state"] != "DRAFT_READY" or not row["run_id"]:
            return None
        mission, run, pr = binding(tx, row["run_id"])
        if mission.id != mission_id:
            raise StorageError("storage.delivery_binding_mismatch")
        receipts = [node for node in related(tx, pr.id, "receipt_of", "in") if node.type == "Receipt"
                    and node.payload.get("run") == run.id
                    and (node.payload.get("effect") != "merge" or has_merge_commit(node))]
        effect = "pull_request_closed" if closed else "merge"
        candidates = [node for node in receipts if node.payload.get("effect") == effect]
        if receipt is not None:
            candidates = [node for node in candidates if node.id == receipt.id and node.digest == receipt.digest]
            if not candidates:
                raise StorageError("storage.delivery_receipt_binding_mismatch")
        if not candidates or (closed and any(node.payload.get("effect") == "merge" for node in receipts)):
            return None
        proof = max(candidates, key=lambda node: (node.created_at, node.id))
        detail = receipt_detail(tx, proof, pr, closed=closed)
        request = ObservedEvent(mission_id=mission_id, to_state="CANCELLED" if closed else "MERGED",
            trigger="delivery_closed" if closed else "merge_finalized", expected_version=row["version"], detail=detail,
            blocked="The delivered pull request was closed without merging." if closed else None)
        result = tx.apply_workflow(request)
        withdraw(tx, mission_id, "resolved: pull request closed without merging" if closed else "resolved: pull request merged")
        return result, run.id
