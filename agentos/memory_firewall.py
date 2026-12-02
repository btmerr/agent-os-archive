"""Deterministic memory firewall: which Memory nodes may reach a prompt.

Memory nodes are durable planning authority — the Oracle treats them as
observed history. The write path records whatever a caller asserts, so the
read path must decide which recorded statements are allowed to govern a
planning prompt. This module is that decision: a pure screen over existing
graph facts (payload scope, provenance creator, supersedes edges). No LLM
judgment of content, no new schema, no writes.

Three exclusions, in check order:

- scope_mismatch — the memory belongs to a different repository root.
- superseded — a newer Memory supersedes it; a corrected fact must never
  reach a prompt alongside (or instead of) its successor.
- untrusted_creator — provenance.creator is outside TRUSTED_MEMORY_CREATORS.
  An agent that merely summarized untrusted web/issue/repo/tool content into
  a memory must not have that summary treated as durable planning authority,
  however plausible the statement text reads.

Supersedes remains the only invalidation/correction mechanism; the firewall
reuses it as-is and never decides between contradictory memories itself.
"""

from __future__ import annotations

from .graph import Graph, Node

TRUSTED_MEMORY_CREATORS = frozenset({"agentos", "brian"})


def screen_memory(node: Node, graph: Graph, *, repo_root: str) -> dict:
    """Screen one Memory node; return its structured inclusion decision.

    The decision always carries provenance (creator, kind, source pointer);
    ``reason`` is populated only when the node is excluded.
    """
    payload = node.payload if isinstance(node.payload, dict) else {}
    scope = payload.get("scope") or {}
    source = payload.get("source") or {}
    creator = node.provenance.get("creator")
    decision = {
        "memory_id": node.id,
        "included": False,
        "reason": None,
        "creator": creator,
        "kind": payload.get("kind"),
        "source_node_type": (source.get("node_type")
                             if isinstance(source, dict) else None),
        "has_source_reference": bool(
            source.get("node_id") if isinstance(source, dict) else None),
    }
    if str(scope.get("repo_root") or "") != str(repo_root or ""):
        decision["reason"] = "scope_mismatch"
    elif graph.neighbors(node.id, edge_type="supersedes", direction="in"):
        decision["reason"] = "superseded"
    elif creator not in TRUSTED_MEMORY_CREATORS:
        decision["reason"] = "untrusted_creator"
    else:
        decision["included"] = True
    return decision


def screen_memories(
    nodes: list[Node], graph: Graph, *, repo_root: str,
) -> list[dict]:
    """Screen each candidate, preserving input order."""
    return [screen_memory(node, graph, repo_root=repo_root)
            for node in nodes]
