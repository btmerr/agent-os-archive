"""Withdraw obsolete grooming cards append-only under one native writer lock."""

from agentos.errors import ServiceError
from agentos.graph import GraphError, _node
from agentos.queue_groom import RETIREMENT_SUGGESTION_KIND, RETIREMENT_BATCH_KIND, suggestion_key
from .database import StorageError
from .ideas import lifecycle, active_job, planning_conversation, decision_targets, require_complete, repository_root


def _withdraw(tx, decision, payload):
    if decision_targets(tx, decision.id, "answers", "in"):
        return False
    answer = tx.put_node("Answer", {"choice": "withdrawn", "approver": "agentos", **payload}, {"creator": "agentos"})
    tx.put_edge(answer.id, decision.id, "answers")
    return True


def _singles(tx, pending, same_repository):
    from .query_pages import complete_rows
    eligible = {node.id for node in pending}
    visited, withdrawn = set(), []
    for decision in pending:
        idea_id = str(decision.payload.get("idea_id") or "")
        if not idea_id or idea_id in visited:
            continue
        try:
            head, ids = lifecycle(tx, idea_id)
        except (GraphError, ServiceError, StorageError):
            visited.add(idea_id)
            continue
        roots = [repository_root(tx.require(identity)) for identity in ids]
        if any(not root for root in roots) or any(not same_repository(roots[0], root) for root in roots[1:]):
            visited.update(ids)
            continue
        visited.update(ids)
        cohort = []
        # A page selects work, never the family facts used to choose its winner.
        # Reach the suggestions through the kind index before decoding, and
        # check each one's own answer edges: NOT IN built the set of every
        # answer edge in the workspace, each with its row-security checks
        # (4.9 M plan cost at production scale, 2026-11-27). OFFSET 0 keeps
        # the check a per-row index lookup instead of an anti-join over all
        # answers. Unindexed history keeps the decoding read.
        from .query_documents import available
        if available(tx.conn, tx.scope, tx.project, "Decision"):
            document, narrowing = "n.query_payload", "AND n.query_kind=md5(%s) "
            narrowed = (RETIREMENT_SUGGESTION_KIND,)
        else:
            document, narrowing, narrowed = "convert_from(n.payload,'UTF8')::jsonb", "", ()
        family = complete_rows(tx.conn, "SELECT * FROM graph_nodes n WHERE workspace_id=%s "
            f"AND project_id=%s AND type='Decision' {narrowing}AND {document}->>'kind'=%s "
            f"AND {document}->>'idea_id'=ANY(%s) "
            "AND NOT EXISTS(SELECT 1 FROM graph_edges e WHERE e.workspace_id=%s AND e.dst=n.id "
            "AND e.kind='asserted' AND e.type='answers' OFFSET 0)",
            (tx.scope.workspace, tx.project, *narrowed, RETIREMENT_SUGGESTION_KIND, list(ids), tx.scope.workspace))
        for node in map(_node, family):
            if str(node.payload.get("idea_id") or "") not in ids:
                continue
            try:
                targets = decision_targets(tx, node.id, "decides", "out")
            except StorageError:
                continue
            if len(targets) == 1 and targets[0].type == "Idea" and targets[0].id == node.payload.get("idea_id"):
                cohort.append(node)
        current = [node for node in cohort if head.payload.get("status") == "queued" and node.payload.get("idea_id") == head.id]
        keep = max(current, key=lambda node: node.id) if current else None
        for stale in cohort:
            if stale.id not in eligible:
                continue
            if keep and stale.id == keep.id:
                continue
            reason = (f"superseded by retirement suggestion {keep.id}" if keep
                      else "idea is no longer a queued current revision")
            if _withdraw(tx, stale, {"reason": reason}):
                withdrawn.append({"decision_id": stale.id, "idea_id": stale.payload.get("idea_id"), "reason": reason})
    return withdrawn


def _batch_stale(tx, decision, same_repository):
    targets = decision_targets(tx, decision.id, "decides", "out")
    candidates = decision.payload.get("candidates") or []
    if not isinstance(candidates, (list, tuple)) or not 2 <= len(candidates) <= 1000:
        return [{"reason": "cohort has an invalid candidate count"}]
    ids = [str(item.get("idea_id") or "") if isinstance(item, dict) else "" for item in candidates]
    if not all(ids) or len(set(ids)) != len(ids):
        return [{"reason": "cohort has invalid or duplicate Idea targets"}]
    if len(targets) != len(ids) or {node.id for node in targets if node.type == "Idea"} != set(ids):
        return [{"reason": "decision targets no longer match the cohort"}]
    stale, roots = [], []
    for item, idea_id in zip(candidates, ids):
        if item.get("outcome_fingerprint") != suggestion_key(idea_id, item.get("evidence") or []):
            stale.append({"idea_id": idea_id, "reason": "outcome fingerprint no longer matches"})
        try:
            head, lifecycle_ids = lifecycle(tx, idea_id)
        except (GraphError, ServiceError):
            stale.append({"idea_id": idea_id, "reason": "idea missing or lifecycle ambiguous"})
            continue
        if head.id != idea_id or head.payload.get("status") != "queued":
            stale.append({"idea_id": idea_id, "current_head": head.id, "status": head.payload.get("status"),
                          "reason": "idea is no longer the queued cohort revision"})
        elif active_job(tx, lifecycle_ids) or planning_conversation(tx, lifecycle_ids):
            stale.append({"idea_id": idea_id, "reason": "idea is no longer eligible for retirement"})
        root = repository_root(head)
        if root:
            roots.append(root)
        else:
            stale.append({"idea_id": idea_id, "reason": "repository identity missing"})
    if roots and any(not same_repository(roots[0], root) for root in roots[1:]):
        stale.append({"reason": "cohort crosses repositories"})
    recorded = decision.payload.get("repo_root")
    if not recorded or any(not same_repository(recorded, root) for root in roots):
        stale.append({"reason": "cohort repository changed"})
    return stale


def reconcile(graph, *, same_repository):
    from .query_documents import available
    kinds = [RETIREMENT_SUGGESTION_KIND, RETIREMENT_BATCH_KIND]
    with graph.transaction() as tx:
        require_complete(tx)
        # This runs inside the write lock on every groom tick; decoding every
        # Decision payload took 0.5 s at idle and timed out 16 times under
        # load (2026-09-10 to 09-14). Narrow through the indexed kind first.
        if available(tx.conn, tx.scope, tx.project, "Decision"):
            narrowing, params = ("AND d.query_kind=ANY(ARRAY(SELECT md5(value) FROM unnest(%s::text[]) value)) "
                                 "AND d.query_payload->>'kind'=ANY(%s)", (tx.scope.workspace, tx.project, kinds, kinds))
        else:
            narrowing, params = ("AND convert_from(d.payload,'UTF8')::jsonb->>'kind'=ANY(%s)", (tx.scope.workspace, tx.project, kinds))
        # Each candidate's own answer edges, as a per-row index lookup (OFFSET 0):
        # NOT IN built every answer edge in the workspace with its row-security
        # checks on each groom tick (1.36 M plan cost at production scale, 2026-11-27).
        query = ("SELECT d.* FROM graph_nodes d WHERE d.workspace_id=%s AND d.project_id=%s AND d.type='Decision' "
            f"{narrowing} AND NOT EXISTS ("
            "SELECT 1 FROM graph_edges e JOIN graph_nodes a ON a.workspace_id=e.workspace_id AND a.id=e.src "
            "WHERE e.workspace_id=%s AND e.dst=d.id AND e.type='answers' AND e.kind='asserted' AND a.type='Answer' "
            "OFFSET 0) "
            "ORDER BY d.id DESC")
        from .sweep_pages import read_page
        page = read_page(graph, 'groom-open-decisions', query, (*params, tx.scope.workspace))
        pending = [_node(row) for row in page.items]
        withdrawn = _singles(tx, [node for node in pending if node.payload["kind"] == RETIREMENT_SUGGESTION_KIND], same_repository)
        for decision in reversed(pending):
            if decision.payload["kind"] != RETIREMENT_BATCH_KIND:
                continue
            try:
                stale = _batch_stale(tx, decision, same_repository)
            except StorageError:
                continue  # hidden/misbound lineage never authorizes a write
            if not stale:
                continue
            candidates = decision.payload.get("candidates") or []
            results = [{"idea_id": item.get("idea_id"), "outcome_fingerprint": item.get("outcome_fingerprint"), "result": "withdrawn"}
                       for item in candidates if isinstance(item, dict)] if isinstance(candidates, (list, tuple)) else []
            if _withdraw(tx, decision, {"reason": "queue-groom retirement cohort became stale", "candidate_results": results, "stale": stale}):
                withdrawn.append({"decision_id": decision.id, "reason": "stale cohort", "stale": stale})
        page.finish()
        return withdrawn
