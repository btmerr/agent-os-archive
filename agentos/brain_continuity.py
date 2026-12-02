"""Exact graph-identity proof for Brain provider and model continuity."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .brain import BRAIN_EPOCH, thread_view
from .execution_contract import canonical_json_bytes


class BrainContinuityError(RuntimeError):
    """A durable Brain authority marker moved or disappeared."""


def canonical_digest(value: object) -> str:
    """Stable ``sha256:`` digest over the one canonical JSON encoding.

    Shared by every continuity snapshot so two snapshot builders cannot
    disagree about what "the same content" means.
    """
    return "sha256:" + hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _digest(value: object) -> str:
    return canonical_digest(value)


def _same_repository(left: object, right: object) -> bool:
    try:
        return Path(str(left)).resolve() == Path(str(right)).resolve()
    except (OSError, RuntimeError, ValueError):
        return str(left) == str(right)


def node_record(node) -> dict[str, Any]:
    """The one durable graph-node record shape used by every snapshot."""
    return {
        "id": node.id, "type": node.type,
        "schema_version": node.schema_version,
        "payload": dict(node.payload),
        "provenance": dict(node.provenance),
        "digest": node.digest, "created_at": node.created_at,
    }


def edge_record(edge) -> dict[str, Any]:
    """The one durable graph-edge record shape used by every snapshot."""
    return {
        "id": edge.id, "src": edge.src, "dst": edge.dst,
        "type": edge.type, "kind": edge.kind, "weight": edge.weight,
        "method": edge.method, "created_at": edge.created_at,
    }


def graph_snapshot(
    graph, repo_root: str | Path, *, memory_id: str,
    seed_ids: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Capture exact raw artifacts and authority bindings for one drill.

    Provider session IDs are deliberately absent. They are process-local resume
    hints and are not part of the continuity contract. ``seed_ids`` narrows the
    proof to drill-owned artifacts; unrelated historical or later graph entries
    cannot weaken or accidentally fail it.
    """
    repo = str(Path(repo_root).resolve())
    memory = graph.get(memory_id)
    if memory is None or memory.type != "Memory":
        raise BrainContinuityError(f"memory missing: {memory_id}")
    if not _same_repository(
            (memory.payload.get("scope") or {}).get("repo_root"), repo):
        raise BrainContinuityError(f"memory outside repository: {memory_id}")

    entries = thread_view(
        graph, repo, limit=None, same_repository=_same_repository,
        brain_epoch=BRAIN_EPOCH,
    )
    by_id = {str(entry["id"]): entry for entry in entries if entry.get("id")}
    ids = {str(value) for value in (seed_ids or {}).values() if value}
    ids.add(memory.id)
    if not seed_ids:
        goals = [
            entry for entry in entries
            if entry.get("agent_role") == "operator"
            and entry.get("kind") == "intent"
            and entry.get("superseded") is not True
        ]
        if len(goals) != 1:
            raise BrainContinuityError(
                f"expected one current standing intent, found {len(goals)}")
        ids.add(str(goals[0]["id"]))

    missing = sorted(node_id for node_id in ids if graph.get(node_id) is None)
    if missing:
        raise BrainContinuityError(f"seed nodes missing: {missing}")
    nodes = {node_id: node_record(graph.require(node_id)) for node_id in sorted(ids)}

    edge_records = {}
    for node_id in ids:
        for direction in ("in", "out"):
            for edge, _neighbor in graph.neighbors(node_id, direction=direction):
                edge_records[edge.id] = edge_record(edge)

    authorization_id = (seed_ids or {}).get("authorization_id")
    authorization_entry = by_id.get(str(authorization_id)) \
        if authorization_id else None
    if authorization_id and authorization_entry is None:
        raise BrainContinuityError(
            f"authorization projection missing: {authorization_id}")
    authorization = None
    if authorization_entry is not None:
        authority_payload = nodes[str(authorization_id)]["payload"]
        authorization = {
            "id": authorization_id,
            "action": authority_payload.get("action"),
            "target": authority_payload.get("target"),
            "ask_first": authority_payload.get("ask_first"),
            "proposal_digest": authority_payload.get("proposal_digest"),
            "state_digest": authority_payload.get("state_digest"),
            "branch_id": authority_payload.get("branch_id"),
            "branch_origin_id": authority_payload.get("branch_origin_id"),
            "answered": authorization_entry.get("answered"),
            "choice": authorization_entry.get("choice"),
            "receipt": authorization_entry.get("receipt"),
        }

    branch_activation_id = (seed_ids or {}).get("branch_activation_id")
    branch_activation = nodes.get(str(branch_activation_id)) \
        if branch_activation_id else None
    if branch_activation is not None:
        payload = branch_activation["payload"]
        branch_binding = {
            "activation_id": branch_activation["id"],
            "branch_id": payload.get("branch_id"),
            "branch_origin_id": payload.get("branch_origin_id"),
            "standing_intent_id": payload.get("standing_intent_id"),
            "proposal_digest": payload.get("proposal_digest"),
            "state_digest": payload.get("state_digest"),
        }
    else:
        branch_binding = None

    durable = {
        "repo_root": repo, "brain_epoch": BRAIN_EPOCH,
        "memory_id": memory.id,
        "standing_intent_id": (seed_ids or {}).get("standing_intent_id"),
        "active_branch_id": (seed_ids or {}).get("operator_steer_id"),
        "authorization": authorization,
        "branch_activation": branch_binding,
        "nodes": nodes,
        "edges": [edge_records[key] for key in sorted(edge_records)],
    }
    return {**durable, "snapshot_digest": _digest(durable)}


def assert_snapshot_preserved(before: Mapping[str, Any], after: Mapping[str, Any]) -> None:
    """Require every pre-switch raw artifact and binding to remain exact."""
    failures: list[str] = []
    for key in (
        "repo_root", "brain_epoch", "memory_id", "standing_intent_id",
        "active_branch_id", "authorization", "branch_activation",
    ):
        if after.get(key) != before.get(key):
            failures.append(key)
    after_nodes = after.get("nodes") or {}
    for node_id, node in (before.get("nodes") or {}).items():
        if after_nodes.get(node_id) != node:
            failures.append(f"node changed {node_id}")
    after_edges = {
        _digest(edge): edge for edge in after.get("edges") or []
        if isinstance(edge, Mapping)
    }
    for edge in before.get("edges") or []:
        if not isinstance(edge, Mapping) or _digest(edge) not in after_edges:
            failures.append(
                f"edge changed {edge.get('id') if isinstance(edge, Mapping) else '?'}")
    if failures:
        raise BrainContinuityError("continuity violation: " + "; ".join(failures))


__all__ = [
    "BrainContinuityError", "assert_snapshot_preserved", "canonical_digest",
    "edge_record", "graph_snapshot", "node_record",
]
