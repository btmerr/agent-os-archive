"""Bounded, epoch-scoped analytics for artifact lineage impact.

This module measures links between graph artifacts.  It does not describe
source-code dependencies, runtime reachability, or operational blast radius.
"""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from .impact import (
    LINEAGE_INCOMING_EDGE_TYPES,
    LINEAGE_OUTGOING_EDGE_TYPES,
)


DEFAULT_NODE_CAP = 500
DEFAULT_DEPTH_CAP = 12
LINEAGE_LABEL = "artifact lineage impact"

NodeKey = tuple[int, str]


@dataclass(frozen=True)
class _LineageIndex:
    node_types: Mapping[NodeKey, str]
    adjacency: Mapping[NodeKey, tuple[tuple[NodeKey, str], ...]]
    data_quality: Mapping[str, int]


def _node(row: Mapping[str, Any]) -> tuple[NodeKey, str] | None:
    epoch = row.get("epoch")
    node_id = row.get("node_id", row.get("id"))
    node_type = row.get("node_type", row.get("type"))
    if (not isinstance(epoch, int) or isinstance(epoch, bool) or epoch <= 0
            or not isinstance(node_id, str) or not node_id
            or not isinstance(node_type, str) or not node_type):
        return None
    return (epoch, node_id), node_type


def _edge(row: Mapping[str, Any]) -> tuple[int, str, str, str] | None:
    epoch = row.get("epoch")
    src = row.get("src")
    dst = row.get("dst")
    edge_type = row.get("edge_type", row.get("type"))
    edge_kind = row.get("edge_kind", row.get("kind"))
    if (not isinstance(epoch, int) or isinstance(epoch, bool) or epoch <= 0
            or not isinstance(src, str) or not src
            or not isinstance(dst, str) or not dst
            or not isinstance(edge_type, str) or not edge_type
            or not isinstance(edge_kind, str) or not edge_kind):
        return None
    if edge_kind != "asserted":
        return None
    return epoch, src, dst, edge_type


def _build_index(
    nodes: Iterable[Mapping[str, Any]],
    edges: Iterable[Mapping[str, Any]],
) -> _LineageIndex:
    node_types: dict[NodeKey, str] = {}
    malformed_nodes = 0
    duplicate_nodes = 0
    for row in nodes:
        parsed = _node(row)
        if parsed is None:
            malformed_nodes += 1
            continue
        key, node_type = parsed
        if key in node_types:
            duplicate_nodes += 1
            continue
        node_types[key] = node_type

    adjacency_sets: dict[NodeKey, set[tuple[NodeKey, str]]] = defaultdict(set)
    malformed_edges = 0
    ignored_edges = 0
    missing_endpoint_edges = 0
    for row in edges:
        parsed = _edge(row)
        if parsed is None:
            # Distinguish valid non-asserted rows from malformed rows.
            kind = row.get("edge_kind", row.get("kind"))
            if kind != "asserted" and isinstance(kind, str):
                ignored_edges += 1
            else:
                malformed_edges += 1
            continue
        epoch, src, dst, edge_type = parsed
        src_key, dst_key = (epoch, src), (epoch, dst)
        if src_key not in node_types or dst_key not in node_types:
            missing_endpoint_edges += 1
            continue
        if edge_type in LINEAGE_OUTGOING_EDGE_TYPES:
            adjacency_sets[src_key].add((dst_key, edge_type))
        elif edge_type in LINEAGE_INCOMING_EDGE_TYPES:
            adjacency_sets[dst_key].add((src_key, edge_type))
        else:
            ignored_edges += 1

    adjacency = {
        key: tuple(sorted(steps, key=lambda item: (
            item[0][0], item[0][1], item[1])))
        for key, steps in adjacency_sets.items()
    }
    quality = {
        "malformed_nodes": malformed_nodes,
        "duplicate_nodes": duplicate_nodes,
        "malformed_edges": malformed_edges,
        "missing_endpoint_edges": missing_endpoint_edges,
        "ignored_edges": ignored_edges,
    }
    return _LineageIndex(
        node_types=MappingProxyType(node_types),
        adjacency=MappingProxyType(adjacency),
        data_quality=MappingProxyType(quality),
    )


def _closure_from_index(
    index: _LineageIndex,
    *,
    root_epoch: int,
    root_id: str,
    node_cap: int,
    depth_cap: int,
) -> dict[str, Any]:
    node_types = index.node_types
    root = (root_epoch, root_id)
    if root not in node_types:
        raise KeyError(f"artifact not found in epoch {root_epoch}: {root_id}")

    seen = {root}
    queue = deque([(root, 0)])
    descendants: list[dict[str, Any]] = []
    truncation_reasons: set[str] = set()
    while queue:
        current, depth = queue.popleft()
        steps = index.adjacency.get(current, ())
        unseen = [(key, edge_type) for key, edge_type in steps
                  if key not in seen]
        if depth >= depth_cap:
            if unseen:
                truncation_reasons.add("depth_cap")
            continue
        for key, edge_type in unseen:
            if key in seen:
                continue
            if len(descendants) >= node_cap:
                truncation_reasons.add("node_cap")
                continue
            seen.add(key)
            next_depth = depth + 1
            descendants.append({
                "epoch": key[0],
                "node_id": key[1],
                "node_type": node_types[key],
                "depth": next_depth,
                "via_edge_type": edge_type,
            })
            queue.append((key, next_depth))

    type_counts = dict(sorted(Counter(
        item["node_type"] for item in descendants).items()))
    truncated = bool(truncation_reasons)
    count = len(descendants)
    return {
        "label": LINEAGE_LABEL,
        "scope": "epoch",
        "root": {
            "epoch": root_epoch,
            "node_id": root_id,
            "node_type": node_types[root],
        },
        "descendants": descendants,
        "descendant_count": count,
        "impact_display": f">={count}" if truncated else str(count),
        "type_counts": type_counts,
        "max_depth": max((item["depth"] for item in descendants), default=0),
        "exact": not truncated,
        "truncated": truncated,
        "truncation": {
            "reasons": sorted(truncation_reasons),
            "node_cap": node_cap,
            "depth_cap": depth_cap,
        },
        "data_quality": dict(index.data_quality),
    }


def artifact_lineage_closure(
    nodes: Iterable[Mapping[str, Any]],
    edges: Iterable[Mapping[str, Any]],
    *,
    root_epoch: int,
    root_id: str,
    node_cap: int = DEFAULT_NODE_CAP,
    depth_cap: int = DEFAULT_DEPTH_CAP,
) -> dict[str, Any]:
    """Return one bounded dependency-direction closure for an artifact.

    The cap counts descendants, not the root.  Bad rows and dangling edges are
    reported and excluded.  They do not make an otherwise complete closure
    look truncated because they cannot establish a lineage fact.
    """
    if node_cap < 0 or depth_cap < 0:
        raise ValueError("node_cap and depth_cap must be non-negative")
    if (not isinstance(root_epoch, int) or isinstance(root_epoch, bool)
            or root_epoch <= 0 or not isinstance(root_id, str) or not root_id):
        raise ValueError("root_epoch and root_id must identify an artifact")

    index = _build_index(nodes, edges)
    return _closure_from_index(
        index, root_epoch=root_epoch, root_id=root_id,
        node_cap=node_cap, depth_cap=depth_cap)


def rank_idea_lineage(
    nodes: Iterable[Mapping[str, Any]],
    edges: Iterable[Mapping[str, Any]],
    *,
    node_cap: int = DEFAULT_NODE_CAP,
    depth_cap: int = DEFAULT_DEPTH_CAP,
    top: int = 20,
) -> dict[str, Any]:
    """Return bounded compact rankings for Idea artifact lineages."""
    if not isinstance(top, int) or isinstance(top, bool) or top <= 0:
        raise ValueError("top must be a positive integer")
    if node_cap < 0 or depth_cap < 0:
        raise ValueError("node_cap and depth_cap must be non-negative")
    index = _build_index(nodes, edges)
    roots = {key for key, node_type in index.node_types.items()
             if node_type == "Idea"}

    def compact(result: dict[str, Any]) -> dict[str, Any]:
        return {key: result[key] for key in (
            "label", "scope", "root", "descendant_count", "impact_display",
            "type_counts", "max_depth", "exact", "truncated", "truncation",
        )}

    exact: list[dict[str, Any]] = []
    truncated: list[dict[str, Any]] = []
    truncated_count = 0
    for epoch, node_id in sorted(roots):
        result = compact(_closure_from_index(
            index, root_epoch=epoch, root_id=node_id,
            node_cap=node_cap, depth_cap=depth_cap))
        if result["exact"]:
            exact.append(result)
        else:
            truncated_count += 1
            # Truncated closures have lower bounds, not comparable scores.  A
            # stable bounded sample is enough to expose them without making a
            # large graph report scale with every Idea.
            if len(truncated) < top:
                truncated.append(result)

    exact.sort(key=lambda result: (
        -result["descendant_count"], result["root"]["epoch"],
        result["root"]["node_id"]))
    ranked = []
    for rank, result in enumerate(exact[:top], 1):
        ranked.append({**result, "rank": rank})
    unranked = [{**result, "rank": None} for result in truncated]
    return {
        "label": LINEAGE_LABEL,
        "ranking_basis": "exact descendant count",
        "top": top,
        "idea_root_count": len(roots),
        "exact_count": len(exact),
        "truncated_count": truncated_count,
        "ranked_exact": ranked,
        "unranked_lower_bounds": unranked,
    }
