"""Exact PR-scoped gate evidence and atomic native blockage attention."""

from .database import StorageError
from .delivery_decisions import mission_row
from .delivery_settlement import binding, record_binding, related


def current(tx, run_id, pr):
    mission, run, recorded = binding(tx, run_id)
    row = mission_row(tx, mission.id, run.id)
    if recorded.id != pr.id or recorded.digest != pr.digest:
        raise StorageError("storage.delivery_binding_mismatch")
    if row["state"] not in {"DRAFT_READY", "RECOMPOSE_BLOCKED", "FAILED"}:
        raise StorageError("storage.delivery_state_changed")
    return mission, run, recorded


def receipts(tx, run_id, pr):
    candidates = [node for node in related(tx, pr.id, "receipt_of", "in")
                  if node.type == "Receipt" and node.payload.get("effect") == "prospective_merge_gate"
                  and node.payload.get("run") == run_id]
    for node in candidates:
        targets = related(tx, node.id, "receipt_of")
        if len(targets) != 1 or targets[0].id != pr.id:
            raise StorageError("storage.delivery_gate_binding_mismatch")
    return candidates


def put(tx, run_id, pr, evidence):
    if (evidence.get("effect") != "prospective_merge_gate" or evidence.get("run") != run_id
            or evidence.get("url") != pr.payload["url"]):
        raise StorageError("storage.delivery_gate_binding_mismatch")
    proof = tx.put_node("Receipt", evidence, {"creator": "agentos"})
    tx.put_edge(proof.id, pr.id, "receipt_of")
    return proof


def record(graph, run_id, pr, evidence):
    with graph.transaction() as tx:
        current(tx, run_id, pr)
        return put(tx, run_id, pr, evidence)


def prior_blocked(graph, run_id, pr, inputs):
    """The newest non-green gate on these exact inputs that holds a test verdict.

    An operational failure (gate lock busy, Fly unavailable, an environment-only
    red) says nothing about the code, so the timed same-base re-arm runs the gate
    again. Replaying that receipt aborted all three re-drives of PR #1343 within
    seconds (2026-10-31).
    """
    from .delivery_recovery_cards import operational
    with graph.transaction() as tx:
        current(tx, run_id, pr)
        candidates = [node for node in receipts(tx, run_id, pr)
                      if node.payload.get("base") == inputs["base"]
                      and node.payload.get("candidate") == inputs["candidate"]
                      and node.payload.get("disposition") != "green"
                      and not operational(node.payload)]
        return max(candidates, key=lambda node: (node.created_at, node.id), default=None)


def should_offer(tx, url, *, reraise):
    # Filter the PR identity before the bound. Unrelated project activity can
    # never push an earlier blockage out of a global recent-card window.
    row = tx.conn.execute("SELECT n.id FROM graph_nodes n WHERE n.workspace_id=%s AND n.project_id=%s "
        # The stored document: decoding every card's bytes took 4 s under the commit-order lock.
        "AND n.type='Decision' AND (n.query_payload->>'title'=%s OR "
        "(n.query_payload->>'kind'='auto_merge_blocked' AND n.query_payload->>'pr_url'=%s)) "
        "AND (NOT %s OR NOT EXISTS(SELECT 1 FROM graph_edges e WHERE e.workspace_id=n.workspace_id "
        "AND e.dst=n.id AND e.type='answers' AND e.kind='asserted')) LIMIT 1",
        (tx.scope.workspace, tx.project, f"Auto-merge blocked: {url}", url, reraise)).fetchone()
    return row is None


def blockage(graph, mission_id, run, pr, record, *, evidence, card_payload, reraise):
    with graph.transaction() as tx:
        mission, recorded_run, recorded_pr = record_binding(tx, run.id, record)
        current(tx, run.id, pr)
        if mission.id != mission_id or recorded_run.digest != run.digest:
            raise StorageError("storage.delivery_binding_mismatch")
        if evidence is not None:
            candidates = [node for node in receipts(tx, run.id, recorded_pr)
                if node.payload.get("reviewed_head") == evidence.get("reviewed_head")
                and node.payload.get("new_base") == evidence.get("new_base")]
            latest = max(candidates, key=lambda node: node.id, default=None)
            duplicate = ("reviewed_head" in evidence and "fingerprint" in evidence and latest is not None
                         and latest.payload.get("fingerprint") == evidence["fingerprint"])
            if not duplicate:
                put(tx, run.id, recorded_pr, evidence)
        if not should_offer(tx, record.url, reraise=reraise):
            return None
        card = tx.put_node("Decision", card_payload, {"creator": "agentos", "mission": mission_id})
        tx.put_edge(card.id, mission_id, "decides")
        return card
