"""Bound native collection materialization to one committed read snapshot."""

from agentos.ids import content_digest
from .database import require_project


def materialize(graph, *, limit, bound, repository_root, row_builder, rows_builder, projection):
    # One MVCC snapshot replaces repeated independent graph transactions
    # and retries caused by unrelated workspace journal traffic.
    if projection == 'summary':
        from .read_batch import batch
        from .summary_reads import page
        # The summary rows read a handful of facts per Mission; inside one
        # batch those facts are prefetched in sets (summary_reads.facts)
        # instead of one transaction per Mission per kind. The page passes
        # the only prefetch signal, so a batch opened by any other caller
        # never inherits these reads.
        with graph.database.read_snapshot(graph.scope), page(graph, prefetch=True), batch(graph):
            total, rows, missions = _select(graph, limit, bound, repository_root, row_builder, rows_builder)
            return total, rows, missions, _flat(graph.integrity_observation()), None
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        total, rows, missions = _select(graph, limit, bound, repository_root, row_builder, rows_builder)
        # The proof and the token come from the same snapshot as the rows.
        chain, token = graph.snapshot_integrity(conn)
        binding = None
        if projection == "execution":
            binding = content_digest({"format": "agentos-execution-snapshot", "version": 3, "backend": "postgres",
                                      "workspace": str(graph.scope.workspace), "project": str(graph.project),
                                      "principal": str(graph.scope.principal),
                                      "position": _ownership_position(conn, graph, token),
                                      "chain_healthy": bool(chain.get("healthy"))})
        return total, rows, missions, _flat(chain), binding


def _select(graph, limit, bound, repository_root, row_builder, rows_builder):
    total = graph.mission_count(repository_root=repository_root)
    rows = graph.mission_rows(repository_root=repository_root, bound=bound, limit=limit, probe=True)
    selected = rows[:limit]
    return total, rows, rows_builder(selected) if rows_builder else [row_builder(row) for row in selected]


def _ownership_position(conn, graph, token):
    """Every input execution ownership is derived from, at this snapshot.

    Graph nodes and asserted edges are bound by the verified head positions.
    Mission rows are bound by their count and the journal position of the
    last mission write: each create, transition, and blocker update stamps a
    new, strictly increasing ``source_position``. The workspace journal head
    itself is left out; unrelated traffic must not invalidate the page.
    """
    row = conn.execute("SELECT count(*) AS n,coalesce(max(source_position),0) AS position FROM missions "
                       "WHERE workspace_id=%s AND project_id=%s", (graph.scope.workspace, graph.project)).fetchone()
    return {"nodes": None if token is None else token[1], "edges": None if token is None else token[2],
            "missions": row["position"], "mission_count": row["n"]}


def _flat(chain):
    """Expose the payload-chain counts at the top level, as the compat shape does."""
    payload = chain.get("payload_chain") or {}
    return {**chain, "checked_count": payload.get("checked_count"),
            "grandfathered_count": payload.get("grandfathered_count")}
