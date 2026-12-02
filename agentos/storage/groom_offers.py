"""Create one native grooming offer after checking live lifecycle authority."""

import json
import re

from agentos.ids import canonical_json
from agentos.queue_groom import suggestion_key, retirement_batch_key
from agentos.queue_groom_decisions import suggestion_payload
from .database import StorageError
from .ideas import lifecycle, active_job, planning_conversation, require_complete, repository_root


def suggest(graph, finding, *, option_effects, observed_at):
    finding = json.loads(canonical_json(finding))
    idea_id, evidence = finding["idea_id"], finding["evidence"]
    if (not isinstance(idea_id, str) or not isinstance(evidence, list) or not evidence
            or finding["suggestion_key"] != suggestion_key(idea_id, evidence)
            or not isinstance(finding["authority_sha"], str) or not re.fullmatch(r"[0-9a-f]{40}", finding["authority_sha"])):
        raise StorageError("storage.groom_finding_invalid")
    with graph.transaction() as tx:
        head, ids = lifecycle(tx, idea_id)
        if head.id != idea_id or head.payload.get("status") != "queued" or active_job(tx, ids) or planning_conversation(tx, ids):
            return None
        existing = tx.conn.execute("SELECT 1 FROM graph_nodes d WHERE d.workspace_id=%s AND d.type='Decision' "
            "AND convert_from(d.payload,'UTF8')::jsonb->>'kind'='queue_groom_retirement' "
            "AND (convert_from(d.payload,'UTF8')::jsonb->>'suggestion_key'=%s OR "
            "(convert_from(d.payload,'UTF8')::jsonb->>'idea_id'=ANY(%s) AND NOT EXISTS ("
            "SELECT 1 FROM graph_edges e JOIN graph_nodes a ON a.workspace_id=e.workspace_id AND a.id=e.src "
            "WHERE e.workspace_id=d.workspace_id AND e.dst=d.id AND e.type='answers' AND e.kind='asserted' AND a.type='Answer'))) LIMIT 1",
            (tx.scope.workspace, finding["suggestion_key"], list(ids))).fetchone()
        if existing:
            return None
        payload = suggestion_payload(head, finding, option_effects=option_effects, observed_at=observed_at)
        decision = tx.put_node("Decision", payload, {"creator": "agentos"})
        tx.put_edge(decision.id, head.id, "decides")
        return decision


def suggest_batch(graph, repository_key, payload, *, same_repository):
    payload = json.loads(canonical_json(payload))
    candidates = payload["candidates"]
    ids = [item["idea_id"] for item in candidates]
    fingerprints = [item["outcome_fingerprint"] for item in candidates]
    if (not 2 <= len(ids) <= 1000 or len(set(ids)) != len(ids)
            or payload["kind"] != "queue_groom_retirement_batch"
            or payload["batch_key"] != retirement_batch_key(repository_key, candidates)):
        raise StorageError("storage.groom_batch_invalid")
    for item in candidates:
        if (item["outcome_fingerprint"] != suggestion_key(item["idea_id"], item["evidence"])
                or not re.fullmatch(r"[0-9a-f]{40}", item["authority_sha"])):
            raise StorageError("storage.groom_finding_invalid")
    with graph.transaction() as tx:
        require_complete(tx)
        existing = tx.conn.execute("SELECT 1 FROM graph_nodes d WHERE d.workspace_id=%s AND d.type='Decision' "
            "AND convert_from(d.payload,'UTF8')::jsonb->>'kind'='queue_groom_retirement_batch' AND ("
            "convert_from(d.payload,'UTF8')::jsonb->>'batch_key'=%s OR (EXISTS ("
            "SELECT 1 FROM jsonb_array_elements(convert_from(d.payload,'UTF8')::jsonb->'candidates') item "
            "WHERE item->>'outcome_fingerprint'=ANY(%s)) AND (NOT EXISTS ("
            "SELECT 1 FROM graph_edges e JOIN graph_nodes a ON a.workspace_id=e.workspace_id AND a.id=e.src "
            "WHERE e.workspace_id=d.workspace_id AND e.dst=d.id AND e.type='answers' AND e.kind='asserted' AND a.type='Answer') "
            "OR EXISTS (SELECT 1 FROM graph_edges e JOIN graph_nodes a ON a.workspace_id=e.workspace_id AND a.id=e.src "
            "WHERE e.workspace_id=d.workspace_id AND e.dst=d.id AND e.type='answers' AND e.kind='asserted' AND a.type='Answer' "
            "AND convert_from(a.payload,'UTF8')::jsonb->>'choice' IN ('keep_all','retire_all'))))) LIMIT 1",
            (tx.scope.workspace, payload["batch_key"], fingerprints)).fetchone()
        if existing:
            return None
        for item in candidates:
            head, lifecycle_ids = lifecycle(tx, item["idea_id"])
            root = repository_root(head)
            if (head.id != item["idea_id"] or head.payload.get("status") != "queued" or not root
                    or not same_repository(payload["repo_root"], root) or active_job(tx, lifecycle_ids)
                    or planning_conversation(tx, lifecycle_ids)):
                return None
        decision = tx.put_node("Decision", payload, {"creator": "agentos"})
        for idea_id in ids:
            tx.put_edge(decision.id, idea_id, "decides")
        return decision
