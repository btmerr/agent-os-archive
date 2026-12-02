"""Event-diet Merkle anchors (P2 option 1).

Periodically commits a contiguous ULID window of settled Events as a
Receipt node: ``{kind: event_batch_anchor, merkle_root, first_ulid,
last_ulid, count, log_segment}``. No new node or edge type — an anchor is
an ordinary Receipt, and the ULID range is its only reference, so no edge
is required. See ``corpus/notes/2026-07-30-event-anchor-decision.md``,
option 1.

This module only writes and verifies anchors. It never deletes, compacts,
or stops reading Events out of the graph — the log-store migration that
anchors make possible is separate, later, and an explicit owner decision.
"""

from __future__ import annotations

import hashlib
import json
from typing import Sequence

from .graph import Graph, GraphError, Node
from .ids import content_digest

ANCHOR_KIND = "event_batch_anchor"

#: Events still live in the graph itself — the dedicated event-log store
#: dual-write/cutover is a later, separate mission — so every anchor names
#: the same segment until that store exists.
LOG_SEGMENT = "graph"

DEFAULT_BATCH_SIZE = 500
DEFAULT_MAX_BATCHES_PER_CYCLE = 4


def merkle_root(leaves: Sequence[str]) -> str:
    """Binary SHA-256 Merkle root over hex-digest leaves, oldest first.

    An odd level promotes its last node unchanged rather than duplicating
    it, so a single-leaf batch's root is just that leaf and no level ever
    hashes a pair of identical siblings.
    """
    if not leaves:
        raise ValueError("merkle_root requires at least one leaf")
    level = list(leaves)
    while len(level) > 1:
        paired = []
        for i in range(0, len(level) - 1, 2):
            paired.append(hashlib.sha256(
                (level[i] + level[i + 1]).encode("ascii")).hexdigest())
        if len(level) % 2:
            paired.append(level[-1])
        level = paired
    return level[0]


def _last_anchored_ulid(graph: Graph) -> str:
    """The highest ``last_ulid`` recorded by any prior anchor, or ''."""
    from .storage.database import require_project
    from .storage.query_documents import literal_clause
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        # Without the indexed kind, each cursor read decoded every Receipt
        # under the commit-order lock, up to five times a cycle (3 to 5 s
        # held on the core, 2026-11-10).
        row = conn.execute("SELECT max(convert_from(payload,'UTF8')::jsonb->>'last_ulid') AS cursor "
            "FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Receipt' "
            + literal_clause(conn, graph.scope, graph.project, 'Receipt', 'kind', ANCHOR_KIND)
            + "AND convert_from(payload,'UTF8')::jsonb->>'kind'=%s",
            (graph.scope.workspace, graph.project, ANCHOR_KIND)).fetchone()
        return row['cursor'] or ''


def _select_after(graph: Graph, *, after: str, limit: int) -> list[tuple[str, dict]]:
    """Settled Events with id > after, oldest first, capped at limit."""
    return _native_events(graph, after=after, limit=limit)


def _select_range(graph: Graph, *, first_ulid: str, last_ulid: str) -> list[tuple[str, dict]]:
    """Settled Events with first_ulid <= id <= last_ulid, oldest first."""
    return _native_events(graph, first=first_ulid, last=last_ulid, limit=10001)


def _native_events(graph, *, limit, after=None, first=None, last=None):
    from .storage.database import StorageError, require_project
    if type(limit) is not int or not 1 <= limit <= 10001:
        raise StorageError('storage.event_anchor_limit')
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        rows = conn.execute("SELECT id,payload FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
            "AND type='Event' AND (%s::text IS NULL OR id>%s) "
            "AND (%s::text IS NULL OR id>=%s) AND (%s::text IS NULL OR id<=%s) ORDER BY id LIMIT %s",
            (graph.scope.workspace, graph.project, after, after, first, first, last, last, limit)).fetchall()
        if len(rows) > 10000:
            raise StorageError('storage.event_anchor_limit')
        return [(row['id'], json.loads(row['payload'])) for row in rows]


def next_batch(
    graph: Graph, *, batch_size: int = DEFAULT_BATCH_SIZE,
) -> list[tuple[str, dict]]:
    """The next contiguous window of not-yet-anchored Events, oldest
    first, capped at ``batch_size``. Empty when nothing new needs
    anchoring."""
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    return _select_after(graph, after=_last_anchored_ulid(graph), limit=batch_size)


def _anchor_payload(batch: Sequence[tuple[str, dict]]) -> dict:
    leaves = [content_digest(payload) for _, payload in batch]
    return {
        "kind": ANCHOR_KIND,
        "merkle_root": merkle_root(leaves),
        "first_ulid": batch[0][0],
        "last_ulid": batch[-1][0],
        "count": len(batch),
        "log_segment": LOG_SEGMENT,
    }


def write_anchor(graph: Graph, batch: Sequence[tuple[str, dict]]) -> Node:
    """Commit one Receipt anchoring ``batch``.

    ``batch`` must be non-empty and contiguous in ULID order — the shape
    :func:`next_batch` returns.
    """
    if not batch:
        raise ValueError("write_anchor requires a non-empty batch")
    return graph.put_node("Receipt", _anchor_payload(batch), {"creator": "agentos"})


def run_cycle(
    graph: Graph, *, batch_size: int = DEFAULT_BATCH_SIZE,
    max_batches: int = DEFAULT_MAX_BATCHES_PER_CYCLE,
) -> list[Node]:
    """Anchor up to ``max_batches`` windows of unanchored Events this cycle.

    Idempotent: each call resumes from the last anchor's ``last_ulid``, so
    an already-anchored window is never re-anchored and a cycle with
    nothing new to anchor is a no-op. The whole cycle runs under
    the graph writer lock so a concurrent Event append, or a second overlapping
    call to this function, cannot observe or produce a torn cursor.
    """
    if max_batches < 1:
        raise ValueError("max_batches must be positive")
    written: list[Node] = []
    with graph.transaction():
        for _ in range(max_batches):
            batch = next_batch(graph, batch_size=batch_size)
            if not batch:
                break
            written.append(write_anchor(graph, batch))
    return written


def verify_anchor(graph: Graph, anchor: Node) -> bool:
    """Recompute ``anchor``'s batch from the graph and compare Merkle roots.

    False means the anchored Event range no longer matches what was
    anchored (tampered payload, or a count mismatch); True means the batch
    is intact. Raises :class:`GraphError` if ``anchor`` is not an
    ``event_batch_anchor`` Receipt.
    """
    if anchor.type != "Receipt" or anchor.payload.get("kind") != ANCHOR_KIND:
        raise GraphError("event_anchors.not_an_anchor", anchor.id)
    rows = _select_range(
        graph, first_ulid=str(anchor.payload["first_ulid"]),
        last_ulid=str(anchor.payload["last_ulid"]),
    )
    if len(rows) != int(anchor.payload["count"]):
        return False
    leaves = [content_digest(payload) for _, payload in rows]
    return merkle_root(leaves) == anchor.payload.get("merkle_root")
