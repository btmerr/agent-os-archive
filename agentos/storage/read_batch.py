"""Request-scoped project facts, prefetched in sets for per-item projections.

The open-Decision projection reads the same handful of facts for every card
(answers and targets, the Mission row, queue entry, runs and usage heads),
each in a transaction of its own: about 100 statements per card on the
2026-10-08 production-shaped fixture. Inside ``batch(graph)``, ProjectGraph
reads first consult facts a prefetch loaded with one set-based statement per
kind, all in one read snapshot. A fact that was not prefetched runs the
ordinary read. Any write through the graph drops the facts, so a caller
never reads its own stale state after a write.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy

from agentos.graph import _node
from .database import require_project
from .graph import NODE_COLUMNS, GraphStore, NeighborRequest, project_neighbor_batch, project_neighbors_many

_current = ContextVar("project_read_batch", default=None)
_MISSING = object()


class Facts:
    def __init__(self, graph, *, memo=False, conn=None):
        self.graph, self.tables, self.writes = graph, {}, 0
        # Only inside walk(): every node and neighbor read is kept, and the
        # walk's own snapshot connection serves graph reads directly.
        self.memo, self.conn = memo, conn

    def put(self, table, key, value):
        self.tables.setdefault(table, {})[key] = value


def active(graph):
    """The open Facts for ``graph``, or ``None`` when no batch is collecting."""
    current = _current.get()
    return current if current is not None and current.graph is graph else None


@contextmanager
def batch(graph):
    """Reuse prefetched facts for ``graph`` until this context or a write ends."""
    current = _current.get()
    if current is not None and current.graph is graph:
        yield current
        return
    token = _current.set(Facts(graph))
    try:
        yield _current.get()
    finally:
        _current.reset(token)


@contextmanager
def walk(graph):
    """One read snapshot for a read-only walk over ``graph``; each read made once.

    Per-node walks (project progress reads every child's family, Builds and
    their neighbors) opened a transaction per node and neighbor read: about
    1,300 statements for one ten-child project, most of them repeats and
    per-transaction checks (2026-11-25). Inside one REPEATABLE READ snapshot
    that refuses writes, a repeated read returns the same rows, so keeping
    each node and neighbor result is exact. A node or neighbor read runs on
    the walk's connection with no savepoint of its own: a failed read fails
    the walk. Joining an open transaction, or a graph without a native
    database, reads as before.
    """
    database = getattr(graph, "database", None)
    if database is None or database.transaction_active:
        yield
        return
    from .database import project_snapshot
    with project_snapshot(database, graph.scope, graph.project) as conn:
        token = _current.set(Facts(graph, memo=True, conn=conn))
        try:
            yield
        finally:
            _current.reset(token)


def pinned(graph):
    """The walk's checked snapshot connection while it is this thread's open transaction, else None."""
    current = _current.get()
    if current is None or current.graph is not graph or current.conn is None:
        return None
    open_now = getattr(getattr(graph.database, "_transactions", None), "current", None)
    if open_now is None or open_now[0] is not current.conn or current.conn._num_transactions != 1:
        return None
    return current.conn


def keep(graph, table, key, value):
    """Keep ``value`` for ``key`` inside walk(); returns ``value``."""
    current = _current.get()
    if current is not None and current.graph is graph and current.memo:
        current.put(table, key, list(value) if isinstance(value, list) else value)
    return value


def prefetch(graph, *, nodes=(), neighbors=()):
    """Inside walk(): read unknown nodes, then asserted neighbor requests, one statement each.

    ``neighbors`` holds ``(node_id, edge_type, direction)`` requests, as
    ``ProjectGraph.neighbors`` takes them. A request whose anchor is absent
    stays unknown, so its own read still raises. Outside a walk it reads
    nothing: callers then read one by one as before.
    """
    conn = pinned(graph)
    if conn is None:
        return
    facts = _current.get()
    wanted = [identity for identity in dict.fromkeys(nodes)
              if isinstance(identity, str) and not found(lookup(graph, "node", identity))]
    if wanted:
        fetched = GraphStore(conn, graph.scope, graph.project, project_only=True).get_many(wanted)
        for identity in wanted:
            facts.put("node", identity, fetched.get(identity))
    requests = [NeighborRequest(*request) for request in dict.fromkeys(neighbors)
                if not found(lookup(graph, "neighbors", (*request, "asserted")))]
    if requests:
        found_pairs = project_neighbor_batch(conn, graph.scope, graph.project, requests)
        for request, pairs in found_pairs.items():
            facts.put("neighbors", (*request, "asserted"), pairs)
            _nodes(facts, (node for _, node in pairs))


def lookup(graph, table, key):
    """The prefetched value, or ``_MISSING`` (test with ``found``)."""
    current = _current.get()
    if current is None or current.graph is not graph:
        return _MISSING
    value = current.tables.get(table, {}).get(key, _MISSING)
    if value is _MISSING:
        # A deep copy of the marker is a new object that ``found`` accepts.
        return _MISSING
    # Nodes and edges are frozen; rows and lists are copied for the caller.
    if isinstance(value, list) and table in ("neighbors", "produced"):
        return list(value)
    return deepcopy(value) if table in ("mission_row", "queue", "assessment") else value


def found(value):
    return value is not _MISSING


def remember(graph, key, compute):
    """``compute()`` once per key inside an active batch; always without one.

    A value computed while the batch saw a write is not kept. Callers get a
    copy, so one consumer cannot change what the next one reads.
    """
    current = _current.get()
    if current is None or current.graph is not graph:
        return compute()
    table = current.tables.get("remembered", {})
    if key in table:
        return deepcopy(table[key])
    writes, value = current.writes, compute()
    if current.writes == writes:
        current.tables.setdefault("remembered", {})[key] = deepcopy(value)
    return value


def invalidate(graph):
    current = _current.get()
    if current is not None and current.graph is graph:
        current.tables.clear()
        current.writes += 1


def _nodes(facts, nodes):
    for node in nodes:
        facts.put("node", node.id, node)


def _heads(conn, graph, facts, nodes):
    """Each node's head_of, walked for all nodes at once: one statement per depth.

    Same choice as ProjectGraph.head_of (the newest incoming asserted
    supersedes source by id at each step). A walk that is still moving after
    64 steps is left to head_of, which reports the cycle.
    """
    columns = ','.join('n.' + name for name in NODE_COLUMNS.split(','))
    current = {node.id: node for node in nodes}
    for _ in range(64):
        if not current:
            return
        newer = {row["dst"]: _node(row) for row in conn.execute(
            f"SELECT DISTINCT ON (e.dst) e.dst,{columns} FROM graph_edges e JOIN graph_nodes n "
            "ON n.workspace_id=e.workspace_id AND n.project_id=e.project_id AND n.id=e.src "
            "WHERE e.workspace_id=%s AND e.project_id=%s AND e.dst=ANY(%s) AND e.type='supersedes' "
            "AND e.kind='asserted' ORDER BY e.dst,n.id COLLATE \"C\" DESC",
            (graph.scope.workspace, graph.project, list({node.id for node in current.values()})))}
        for start, node in list(current.items()):
            if node.id in newer:
                current[start] = newer[node.id]
            else:
                facts.put("head", start, node)
                del current[start]


def prefetch_neighbors(graph, nodes, edge_type, directions=("in", "out")):
    """Load the asserted ``edge_type`` neighbors of ``nodes`` into the open batch.

    One statement per direction instead of one per node. Without an open
    batch for a native ``graph`` the ordinary reads run unchanged.
    """
    facts = active(graph)
    if facts is None or not nodes or not hasattr(graph, "database"):
        return
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        _nodes(facts, nodes)
        ids = [node.id for node in nodes]
        for direction in directions:
            _neighbors(conn, graph, facts, ids, edge_type, direction)


def _neighbors(conn, graph, facts, ids, edge_type, direction):
    found_rows = project_neighbors_many(conn, graph.scope, graph.project, ids, edge_type=edge_type, direction=direction)
    for anchor, pairs in found_rows.items():
        facts.put("neighbors", (anchor, edge_type, direction, "asserted"), pairs)
        _nodes(facts, (node for _, node in pairs))
    return found_rows


def _produced_usage(conn, graph, facts, runs):
    rows = conn.execute(
        "SELECT e.src AS anchor_id," + ','.join('n.' + name for name in NODE_COLUMNS.split(',')) +
        " FROM graph_edges e JOIN graph_nodes n ON n.workspace_id=e.workspace_id AND n.project_id=e.project_id "
        "AND n.id=e.dst WHERE e.workspace_id=%s AND e.project_id=%s AND e.src=ANY(%s) AND e.kind='asserted' "
        "AND e.type='produced' AND n.type='Event' AND convert_from(n.payload,'UTF8')::jsonb->>'kind'='run.usage' "
        "ORDER BY e.src,n.id", (graph.scope.workspace, graph.project, [run.id for run in runs])).fetchall()
    events = {run.id: [] for run in runs}
    for row in rows:
        events[row["anchor_id"]].append(_node(row))
    for run_id, nodes in events.items():
        facts.put("produced", (run_id, "run.usage"), nodes)
    return [node for nodes in events.values() for node in nodes]


def _missions(conn, graph, facts, missions):
    ids = [mission.id for mission in missions]
    _mission_rows(conn, graph, facts, ids)
    decisions = [node.id for pairs in _neighbors(conn, graph, facts, ids, "decides", "in").values()
                 for _, node in pairs if node.type == "Decision"]
    _neighbors(conn, graph, facts, decisions, "answers", "in")
    runs = [node for pairs in _neighbors(conn, graph, facts, ids, "executed_as", "out").values()
            for _, node in pairs if node.type == "Run"]
    _heads(conn, graph, facts, _produced_usage(conn, graph, facts, runs))
    conversations = [mission.provenance.get("conversation") for mission in missions]
    conversations = [identity for identity in conversations if isinstance(identity, str)]
    if conversations:
        nodes = GraphStore(conn, graph.scope, graph.project, project_only=True).get_many(conversations)
        for identity in conversations:
            facts.put("node", identity, nodes.get(identity))
        _heads(conn, graph, facts, nodes.values())


def _mission_rows(conn, graph, facts, ids):
    """Mission rows, queue entries and admission-assessment rows by Mission."""
    from .mission_rows import PostgresMissionRows
    from .queue import _view
    rows = {row["mission_id"]: row for row in PostgresMissionRows(graph.database, graph.scope, graph.project).read(
        mission_ids=ids, limit=max(1, len(ids)))}
    queued = {row["mission_id"]: _view(row) for row in conn.execute(
        "SELECT * FROM queue_entries WHERE workspace_id=%s AND project_id=%s AND mission_id=ANY(%s)",
        (graph.scope.workspace, graph.project, ids))}
    assessed = {row["id"]: {"ready_since": row["ready_since"], "held": row["held"]} for row in conn.execute(
        "SELECT m.id,a.ready_since,EXISTS(SELECT 1 FROM admission_holds h WHERE h.workspace_id=m.workspace_id "
        "AND h.project_id=m.project_id AND h.mission_id=m.id AND h.kind='assessment') AS held FROM missions m "
        "LEFT JOIN admission_assessments a ON a.workspace_id=m.workspace_id AND a.project_id=m.project_id "
        "AND a.mission_id=m.id WHERE m.workspace_id=%s AND m.project_id=%s AND m.id=ANY(%s)",
        (graph.scope.workspace, graph.project, ids))}
    for mission_id in ids:
        facts.put("mission_row", mission_id, [rows[mission_id]] if mission_id in rows else [])
        facts.put("queue", mission_id, queued.get(mission_id))
    for mission_id, row in assessed.items():
        facts.put("assessment", mission_id, row)


def open_decisions(graph, project):
    """``project(candidates)`` over open-Decision candidates with prefetched facts.

    Within one batch (a status read asks for the cards once per role) the
    projection is computed once.
    """
    with batch(graph):
        return remember(graph, ("open_decisions", project),
                        lambda: _project_decisions(graph, project))


def _project_decisions(graph, project):
    from .node_reads import decision_candidates
    from .summary_reads import approved_nodes, page
    with batch(graph) as facts, page(graph):
        candidates = decision_candidates(graph)
        with graph.database.read_snapshot(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
            _nodes(facts, candidates)
            ids = [node.id for node in candidates]
            _neighbors(conn, graph, facts, ids, "answers", "in")
            targets = _neighbors(conn, graph, facts, ids, "decides", "out")
            missions = {}
            for pairs in targets.values():
                mission = next((node for _, node in pairs if node.type == "Mission"), None)
                if mission is not None:
                    missions[mission.id] = mission
            if missions:
                _missions(conn, graph, facts, list(missions.values()))
            _nodes(facts, approved_nodes(graph))
        return project(candidates)
