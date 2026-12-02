"""Native PostgreSQL graph appends using the original taxonomy and hash codecs."""

from agentos.graph import (
    EDGE_KINDS, EDGE_TYPES, NODE_TYPES, Edge, GraphError, Node,
    _chain_hash, _edge_chain_hash, _edge_chain_report, _edge_commitment,
    _envelope_chain_hash, _envelope_commitment, _freeze, _node,
    _NodeChainScan, _edge,
)
from collections import namedtuple
from copy import deepcopy
import json
import threading
from agentos.ids import canonical_json, content_digest, ulid, utc_now, without_nul
from .database import StorageError, require_project
from .journal import append

NODE_COLUMNS = ('workspace_id,project_id,id,source_order,type,schema_version,payload,provenance,'
                'digest,chain_hash,envelope_commitment,envelope_chain_hash,created_at')
EDGE_COLUMNS = 'workspace_id,project_id,id,src,dst,type,kind,weight,method,created_at,commitment,chain_hash'


def project_neighbors(conn, scope, project, node_id, *, edge_type=None, direction="out", kind="asserted"):
    """Complete project-only relation, transferred in bounded cursor pages."""
    from .query_pages import complete_rows
    if direction not in {"in", "out", "both"} or kind not in EDGE_KINDS:
        raise ValueError("storage.invalid_traversal")
    require_project(conn, scope, project)
    cache_cte, cache_clause, cache_count, params = '', '', '0', []
    if kind == 'derived':
        from .derived_cache import KIND
        cache_cte = ("cache AS MATERIALIZED (SELECT DISTINCT ON (stream) "
            "convert_from(body,'UTF8')::jsonb->'payload' AS payload FROM journal "
            "WHERE workspace_id=%s AND project_id=%s AND kind=%s "
            "AND stream>=%s AND stream<%s "
            "ORDER BY stream,version DESC), ")
        prefix = f'derived-cache:{project}'
        params.extend((scope.workspace, project, KIND, prefix + ':', prefix + ';'))
        cache_count = '(SELECT count(*) FROM cache)'
        cache_clause = (" AND e.id>coalesce((SELECT (payload->>'through_edge')::bigint "
                        "FROM cache WHERE payload->>'method'=e.method),0)")
    branches = []
    node_columns = ','.join('n.' + name for name in NODE_COLUMNS.split(','))
    params.extend((scope.workspace, project, node_id))
    for index, side in enumerate(("out", "in") if direction == "both" else (direction,)):
        anchor, target = ("src", "dst") if side == "out" else ("dst", "src")
        branches.append(
            f"(SELECT {index} AS side,e.id AS edge_id,row_to_json(e) AS edge,{node_columns} "
            "FROM graph_edges e JOIN graph_nodes n ON n.workspace_id=e.workspace_id "
            f"AND n.project_id=e.project_id AND n.id=e.{target} "
            f"WHERE e.workspace_id=%s AND e.project_id=%s AND e.{anchor}=%s AND e.kind=%s "
            "AND EXISTS (SELECT 1 FROM anchor) AND (%s::text IS NULL OR e.type=%s)"
            + cache_clause + " ORDER BY e.id)")
        params.extend((scope.workspace, project, node_id, kind, edge_type, edge_type))
    rows = list(complete_rows(conn, "WITH " + cache_cte + "anchor AS (SELECT 1 FROM graph_nodes "
        "WHERE workspace_id=%s AND project_id=%s AND id=%s), pairs AS (SELECT * FROM ("
        + ' UNION ALL '.join(branches) + ") traversal ORDER BY side,edge_id) "
        "SELECT EXISTS (SELECT 1 FROM anchor) AS anchor_exists," + cache_count
        + " AS methods,pairs.* FROM (VALUES (1)) seed(x) LEFT JOIN pairs ON true "
        "ORDER BY pairs.side,pairs.edge_id", params))
    if not rows[0]['anchor_exists']:
        raise GraphError("graph.node_missing", node_id)
    return [(_edge(row['edge']), _node(row)) for row in rows if row['edge'] is not None]


class NeighborRequest(namedtuple("NeighborRequest", "node_id edge_type direction")):
    """One asserted traversal: an anchor, an optional edge type, in/out/both."""

    __slots__ = ()

    def __new__(cls, node_id, edge_type=None, direction="out"):
        return super().__new__(cls, node_id, edge_type, direction)


def _neighbor_side(index, anchor, target, skipped):
    node_columns = ','.join('n.' + name for name in NODE_COLUMNS.split(','))
    return (f"SELECT {index} AS side,e.id AS edge_id,row_to_json(e) AS edge,{node_columns} FROM graph_edges e "
            "JOIN graph_nodes n ON n.workspace_id=e.workspace_id AND n.project_id=e.project_id "
            f"AND n.id=e.{target} WHERE r.direction<>'{skipped}' AND e.workspace_id=a.workspace_id "
            f"AND e.project_id=a.project_id AND e.{anchor}=a.id AND e.kind='asserted' "
            "AND (r.edge_type IS NULL OR e.type=r.edge_type)")


# Request values travel only as bound arrays; the text never varies with them.
NEIGHBOR_BATCH = (
    "WITH request AS MATERIALIZED (SELECT ordinal,anchor_id,edge_type,direction "
    "FROM unnest(%s::text[],%s::text[],%s::text[]) WITH ORDINALITY AS r(anchor_id,edge_type,direction,ordinal)) "
    "SELECT r.ordinal,pair.* FROM request r JOIN graph_nodes a ON a.workspace_id=%s AND a.project_id=%s "
    "AND a.id=r.anchor_id LEFT JOIN LATERAL (" + _neighbor_side(0, "src", "dst", "in")
    + " UNION ALL " + _neighbor_side(1, "dst", "src", "out")
    + ") pair ON true ORDER BY r.ordinal,pair.side,pair.edge_id")


def _neighbor_batch(conn, scope, project, requests):
    """``{request: [(Edge, Node)]}`` for distinct requests, one paged statement."""
    from .query_pages import complete_rows
    if not requests:
        return {}
    found = {}
    for row in complete_rows(conn, NEIGHBOR_BATCH, (
            [request.node_id for request in requests], [request.edge_type for request in requests],
            [request.direction for request in requests], scope.workspace, project)):
        pairs = found.setdefault(requests[row["ordinal"] - 1], [])
        if row["edge"] is not None:
            pairs.append((_edge(row["edge"]), _node(row)))
    return {request: found[request] for request in requests if request in found}


def project_neighbor_batch(conn, scope, project, requests):
    """``{request: project_neighbors(...)}`` for mixed asserted requests at once.

    Each request is a NeighborRequest or ``(node_id, edge_type, direction)``;
    ``edge_type`` None matches every type. One keyed statement serves every
    anchor, type and direction; a repeated request is read once. A request
    whose anchor is absent from the project has no entry, while an existing
    anchor without matches maps to ``[]``. Pairs keep project_neighbors order,
    so ``both`` lists out-edges first and a self-loop once on each side.
    """
    wanted = list(dict.fromkeys(NeighborRequest(*request) for request in requests))
    for request in wanted:
        if (not isinstance(request.node_id, str) or request.direction not in {"in", "out", "both"}
                or request.edge_type is not None and not isinstance(request.edge_type, str)):
            raise ValueError("storage.invalid_traversal")
    if not wanted:
        return {}
    require_project(conn, scope, project)
    return _neighbor_batch(conn, scope, project, wanted)


def project_neighbors_many(conn, scope, project, node_ids, *, edge_type, direction):
    """``{anchor: project_neighbors(anchor, ...)}`` for asserted edges of one type.

    One statement for many anchors. An anchor absent from the project has no
    entry, so a caller that falls back to project_neighbors still refuses it.
    """
    if direction not in {"in", "out"} or not isinstance(edge_type, str):
        raise ValueError("storage.invalid_traversal")
    found = _neighbor_batch(conn, scope, project, [
        NeighborRequest(node_id, edge_type, direction) for node_id in sorted(dict.fromkeys(node_ids))])
    return {request.node_id: pairs for request, pairs in found.items()}


def _audit_rows(cursor, cancelled):
    for index, row in enumerate(cursor):
        if cancelled is not None and index % 128 == 0 and cancelled():
            raise StorageError('storage.integrity_observation_stopped')
        yield row


class _EdgeChainCursor:
    """Resumable asserted-edge chain fold; freezes its report at the first break.

    Mirrors agentos.graph._scan_edge_chain_rows row for row, but keeps its
    state so a later pass can continue from the last verified edge.
    """

    __slots__ = ("checked", "grandfathered", "previous", "started", "report")

    def __init__(self):
        self.checked, self.grandfathered, self.previous, self.started, self.report = 0, 0, "", False, None

    def feed(self, row):
        if self.report is not None:
            return
        commitment, chain = row["commitment"], row["chain_hash"]
        if not self.started and commitment is None and chain is None:
            self.grandfathered += 1
            return
        if commitment is None or chain is None:
            self.report = _edge_chain_report(False, self.checked, self.grandfathered, row["id"], "edge_chain_hash_missing")
            return
        expected = _edge_commitment(row["src"], row["dst"], row["type"], row["kind"], row["weight"], row["method"], row["created_at"])
        if commitment != expected:
            self.report = _edge_chain_report(False, self.checked, self.grandfathered, row["id"], "edge_commitment_mismatch")
            return
        self.started = True
        if chain != _edge_chain_hash(self.previous, expected):
            self.report = _edge_chain_report(False, self.checked, self.grandfathered, row["id"], "edge_chain_hash_mismatch")
            return
        self.previous, self.checked = chain, self.checked + 1

    def result(self):
        return self.report if self.report is not None else _edge_chain_report(True, self.checked, self.grandfathered)


def _thawed(cursor):
    """A healthy frozen cursor may keep folding; a broken one stays broken."""
    if cursor.report is not None and cursor.report["healthy"]:
        cursor.report = None
    return cursor


def verify_with_state(conn, workspace, *, cancelled=None, resume=None):
    """Verify every hash dimension in the caller's stable admin snapshot.

    Returns ``(report, state)``. With ``resume`` (a state from an earlier
    healthy pass) only rows appended after that pass are read and folded
    onto the cached chain tails; the head comparison still covers the whole
    workspace. Without it every row is re-hashed. A resumed pass never
    mutates the state it was given, so a broken extension leaves the cached
    proof intact for the next full scan to replace.
    """
    from psycopg.rows import dict_row

    if resume is not None:
        scan = deepcopy(resume["scan"])
        _thawed(scan._payload)
        _thawed(scan._envelope)
        edges = _thawed(deepcopy(resume["edges"]))
        index, tail = resume["index"], resume["tail"]
        node_clause, node_params = " AND source_order>%s", (resume["node_position"],)
        edge_clause, edge_params = " AND id>%s", (resume["edge_id"],)
    else:
        scan, edges, index, tail = _NodeChainScan(), _EdgeChainCursor(), 0, None
        node_clause, node_params, edge_clause, edge_params = "", (), "", ()
    with conn.cursor(name="verify_nodes", row_factory=dict_row) as cursor:
        cursor.execute(f"SELECT {NODE_COLUMNS} FROM agentos.graph_nodes WHERE workspace_id=%s{node_clause} ORDER BY source_order",
                       (workspace, *node_params))
        for row in _audit_rows(cursor, cancelled):
            scan.feed(index, row)
            index += 1
            tail = (row["source_order"], row["chain_hash"], row["envelope_chain_hash"])
    last_edge_id = resume["edge_id"] if resume is not None else 0
    with conn.cursor(name="verify_edges", row_factory=dict_row) as cursor:
        cursor.execute(f"SELECT * FROM agentos.graph_edges WHERE workspace_id=%s AND kind='asserted'{edge_clause} ORDER BY id",
                       (workspace, *edge_params))
        for row in _audit_rows(cursor, cancelled):
            edges.feed(row)
            last_edge_id = row["id"]
    edge_report = edges.result()
    payload, _ = scan.payload_result()
    envelope, _ = scan.envelope_result()
    with conn.cursor(row_factory=dict_row) as cursor:
        head = cursor.execute("SELECT * FROM agentos.graph_heads WHERE workspace_id=%s", (workspace,)).fetchone()
        edge = cursor.execute("SELECT chain_hash FROM agentos.graph_edges WHERE workspace_id=%s AND kind='asserted' "
                              "ORDER BY id DESC LIMIT 1", (workspace,)).fetchone()
        last_edge = cursor.execute("SELECT coalesce(max(id),0) AS id FROM agentos.graph_edges WHERE workspace_id=%s",
                                   (workspace,)).fetchone()["id"]
    expected = (tail[0], tail[1] or "", tail[2] or "") if tail else (0, "", "")
    head_equal = bool(head and (head["node_position"], head["node_hash"], head["envelope_hash"]) == expected
                      and head["edge_position"] == last_edge and head["edge_hash"] == (edge["chain_hash"] or "" if edge else ""))
    report = {"healthy": payload["healthy"] and envelope["healthy"] and edge_report["healthy"] and head_equal,
              "payload_chain": payload, "envelope_chain": envelope, "edge_chain": edge_report, "head_equal": head_equal}
    state = {"scan": scan, "edges": edges, "index": index, "tail": tail,
             "node_position": tail[0] if tail else 0, "edge_id": max(last_edge_id, last_edge if resume is None else last_edge_id)}
    return report, state


def verify(conn, workspace, *, cancelled=None):
    """Verify all original hash dimensions in the caller's stable admin snapshot."""
    return verify_with_state(conn, workspace, cancelled=cancelled)[0]


def extend(conn, workspace, resume):
    """Fold only the rows appended since ``resume`` onto its verified tails."""
    return verify_with_state(conn, workspace, resume=resume)


class EventFolds:
    """Per-process folds over one Event kind, reused until that kind grows.

    Graph nodes are append-only and every writer takes its source_order under
    the workspace graph-head lock, so a snapshot sees a prefix of that order.
    The newest (source_order, id) of the kind then names the fold's exact
    input; a ULID never repeats across divergent restores. Without complete
    query documents the indexed marker could miss a row, so nothing is reused.
    """

    LIMIT = 4096

    def __init__(self):
        self._lock, self._folds = threading.Lock(), {}

    @staticmethod
    def marker(store, kind):
        """The newest Event of ``kind`` as text, '' for none, None when unindexed."""
        bound = (store.scope.workspace, store.project)
        row = store.conn.execute(
            "SELECT NOT EXISTS (SELECT 1 FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Event' "
            "AND (query_payload IS NULL OR query_provenance IS NULL)) AS indexed,"
            "(SELECT source_order::text||' '||id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
            "AND type='Event' AND query_kind=md5(%s) ORDER BY source_order DESC LIMIT 1) AS newest",
            (*bound, *bound, kind)).fetchone()
        return (row["newest"] or "") if row["indexed"] else None

    def read(self, store, kind, key, compute, *, before=False):
        """``compute()``, or its cached copy while no ``kind`` Event was appended.

        ``before`` lets one caller share a marker it read in this snapshot.
        """
        before = self.marker(store, kind) if before is False else before
        if before is None:
            return compute()
        identity = (store.scope.workspace, store.project, kind, key)
        with self._lock:
            cached = self._folds.get(identity)
        if cached is not None and cached[0] == before:
            return deepcopy(cached[1])
        value = compute()
        # A read-committed caller may have seen a newer row while computing.
        if self.marker(store, kind) == before:
            with self._lock:
                if len(self._folds) >= self.LIMIT:
                    self._folds.clear()
                self._folds[identity] = (before, deepcopy(value))
        return value


def _readable_back(type, payload, provenance):
    """The payload and provenance in a form PostgreSQL JSON can read back.

    One stored payload it cannot read breaks every later scan that reads it.
    NaN and infinite numbers are refused. A NUL character is replaced, because
    it arrives in captured command output that the writer does not control.
    """
    try:
        encoded = json.dumps([payload, provenance], allow_nan=False)
    except ValueError as exc:
        if "Out of range float" not in str(exc):
            raise
        raise GraphError("graph.payload_not_finite",
                         f"{type} payload or provenance holds a NaN or infinite number") from None
    if "\\u0000" in encoded:
        return without_nul(payload), without_nul(provenance)
    return payload, provenance


class GraphStore:
    """Transaction-bound object: caller owns Database.transaction(scope)."""

    def __init__(self, conn, scope, project, *, project_only=False):
        self.conn, self.scope, self.project = conn, scope, project
        self.project_only = project_only

    def _heads(self):
        require_project(self.conn, self.scope, self.project, write=True)
        return self.conn.execute("SELECT * FROM graph_heads WHERE workspace_id=%s FOR UPDATE",
                                 (self.scope.workspace,)).fetchone()

    def put_node(self, type, payload, provenance, *, schema_version=1, node_id=None):
        if type not in NODE_TYPES:
            raise GraphError("graph.unknown_node_type", type)
        if "creator" not in provenance:
            raise GraphError("graph.provenance_creator_required", type)
        payload, provenance = _readable_back(type, payload, provenance)
        node = Node(node_id or ulid(), type, schema_version, _freeze(payload),
                    _freeze(provenance), content_digest(payload), utc_now())
        head = self._heads()
        chain = _chain_hash(head["node_hash"], node.digest)
        commitment = _envelope_commitment(node.id, node.type, node.schema_version,
                                           node.digest, node.provenance, node.created_at)
        envelope = _envelope_chain_hash(head["envelope_hash"], commitment)
        self.conn.execute("INSERT INTO graph_nodes(workspace_id,project_id,id,source_order,type,schema_version,"
                          "payload,provenance,digest,chain_hash,envelope_commitment,envelope_chain_hash,created_at) "
                          "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                          (self.scope.workspace, self.project, node.id, head["node_position"] + 1,
                           type, schema_version, canonical_json(node.payload).encode(),
                           canonical_json(node.provenance).encode(), node.digest, chain,
                           commitment, envelope, node.created_at))
        self.conn.execute("UPDATE graph_heads SET node_position=node_position+1,node_hash=%s,envelope_hash=%s "
                          "WHERE workspace_id=%s", (chain, envelope, self.scope.workspace))
        append(self.conn, self.scope, self.project, stream=f"node:{node.id}", version=0,
               kind="graph.node_created", payload={"node_id": node.id, "digest": node.digest,
                                                    "envelope_commitment": commitment, "type": node.type,
                                                    "event_kind": node.payload.get("kind")})
        from .projections import maintain_brain
        maintain_brain(self.conn, self.scope.workspace, self.project, node=node)
        return node

    def get(self, node_id):
        clause = " AND project_id=%s" if self.project_only else ""
        params = (self.scope.workspace, node_id, self.project) if self.project_only else (self.scope.workspace, node_id)
        row = self.conn.execute(f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND id=%s" + clause, params).fetchone()
        return _node(row) if row else None

    def get_many(self, node_ids):
        """``{id: Node}`` for the ids that exist, one statement per thousand ids."""
        wanted = list(dict.fromkeys(node_id for node_id in node_ids if isinstance(node_id, str)))
        clause = " AND project_id=%s" if self.project_only else ""
        found = {}
        for start in range(0, len(wanted), 1000):
            chunk = wanted[start:start + 1000]
            params = (self.scope.workspace, chunk, self.project) if self.project_only else (self.scope.workspace, chunk)
            for row in self.conn.execute(f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND id=ANY(%s)" + clause, params):
                found[row["id"]] = _node(row)
        return found

    def iter_events(self, *, kind, batch_size=500):
        if not isinstance(kind, str) or not kind or type(batch_size) is not int or not 1 <= batch_size <= 1000:
            raise GraphError("graph.event_filter_invalid")
        require_project(self.conn, self.scope, self.project)
        # Callers stream inside write transactions that already hold the
        # workspace commit-order lock (planning probes on every worker tick).
        # Decoding every Event payload to filter by kind took 200 ms at idle
        # on 32k events and seconds under load, and every other writer queued
        # behind it (16 of 19 lock-queue timeouts after a restart,
        # 2026-09-14). The indexed discriminator narrows to the kind first;
        # the exact document check keeps the md5 match honest.
        from .query_documents import available
        if available(self.conn, self.scope, self.project, "Event"):
            narrowing, params = ("AND query_kind=md5(%s) AND query_payload->>'kind'=%s",
                                 (self.scope.workspace, self.project, kind, kind))
        else:
            narrowing, params = ("AND convert_from(payload,'UTF8')::jsonb->>'kind'=%s",
                                 (self.scope.workspace, self.project, kind))
        with self.conn.cursor(name="project_events") as cursor:
            cursor.itersize = batch_size
            cursor.execute(
                f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Event' "
                f"{narrowing} ORDER BY id", params)
            yield from (_node(row) for row in cursor)

    def apply_workflow(self, request):
        from .workflow import WorkflowStore, PostgresWorkflowReducer
        row = WorkflowStore.apply_in_transaction(self.conn, self.scope, self.project, request)
        return PostgresWorkflowReducer.result(request, row)

    def memory_for_source(self, source_id, *, kind=None):
        require_project(self.conn, self.scope, self.project)
        row = self.conn.execute(
            f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Memory' "
            "AND convert_from(payload,'UTF8')::jsonb #>> '{source,node_id}'=%s "
            "AND (%s::text IS NULL OR convert_from(payload,'UTF8')::jsonb->>'kind'=%s) ORDER BY id DESC LIMIT 1",
            (self.scope.workspace, self.project, source_id, kind, kind)).fetchone()
        return _node(row) if row else None

    def has_asserted_edge(self, src, dst, type):
        require_project(self.conn, self.scope, self.project)
        return self.conn.execute("SELECT 1 FROM graph_edges WHERE workspace_id=%s AND project_id=%s "
                                 "AND src=%s AND dst=%s AND type=%s AND kind='asserted' LIMIT 1",
                                 (self.scope.workspace, self.project, src, dst, type)).fetchone() is not None

    def require(self, node_id):
        node = self.get(node_id)
        if node is None:
            raise GraphError("graph.node_missing", node_id)
        return node

    def put_edge(self, src, dst, type, *, kind="asserted", weight=None, method=None):
        if type not in EDGE_TYPES or kind not in EDGE_KINDS:
            raise GraphError("graph.unknown_edge_type" if type not in EDGE_TYPES else "graph.unknown_edge_kind")
        if kind == "derived" and method is None:
            raise GraphError("graph.derived_edge_requires_method")
        endpoints = [self.require(endpoint) for endpoint in (src, dst)]
        # A conversation's root must not change with the reader's memberships.
        if type == "supersedes" and kind == "asserted" and any(node.type == "Conversation" for node in endpoints):
            projects = {row["project_id"] for row in self.conn.execute(
                "SELECT project_id FROM graph_nodes WHERE workspace_id=%s AND id IN (%s,%s)", (self.scope.workspace, src, dst))}
            if any(node.type != "Conversation" for node in endpoints) or projects != {self.project}:
                raise GraphError("conversation.lineage_project_mismatch")
        head, created = self._heads(), utc_now()
        identity = head["edge_position"] + 1
        commitment = (_edge_commitment(src, dst, type, kind, weight, method, created)
                      if kind == "asserted" else None)
        chain = _edge_chain_hash(head["edge_hash"], commitment) if commitment else None
        self.conn.execute(f"INSERT INTO graph_edges({EDGE_COLUMNS}) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                          (self.scope.workspace, self.project, identity, src, dst, type,
                           kind, weight, method, created, commitment, chain))
        self.conn.execute("UPDATE graph_heads SET edge_position=%s,edge_hash=%s WHERE workspace_id=%s",
                          (identity, chain or head["edge_hash"], self.scope.workspace))
        if kind == "asserted":
            append(self.conn, self.scope, self.project, stream=f"edge:{identity}", version=0,
                   kind="graph.edge_created", payload={"edge_id": identity, "commitment": commitment, "type": type})
        edge = Edge(identity, src, dst, type, kind, weight, method, created)
        from .projections import maintain_brain
        maintain_brain(self.conn, self.scope.workspace, self.project, edge=edge)
        return edge

    def nodes_of_type(self, type, *, after="", limit=100):
        if not 1 <= limit <= 1000:
            raise ValueError("storage.invalid_page_size")
        return [_node(row) for row in self.conn.execute(
            f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type=%s "
            "AND id>%s ORDER BY id LIMIT %s", (self.scope.workspace, self.project, type, after, limit))]

    def produced_events(self, node_id, *, kind):
        return [node for _, node in project_neighbors(
            self.conn, self.scope, self.project, node_id, edge_type="produced")
            if node.type == "Event" and node.payload.get("kind") == kind]

    def neighbors(self, node_id, *, direction="out", edge_type=None, limit=100):
        if direction not in {"out", "in"} or not 1 <= limit <= 1000:
            raise ValueError("storage.invalid_traversal")
        self.require(node_id)
        anchor, target = ("src", "dst") if direction == "out" else ("dst", "src")
        where = "workspace_id=%s AND " + anchor + "=%s AND kind='asserted'"
        values = (self.scope.workspace, node_id)
        if edge_type is not None:
            where += " AND type=%s"
            values += (edge_type,)
        rows = self.conn.execute(f"SELECT * FROM graph_edges WHERE {where} ORDER BY id LIMIT %s", values + (limit,))
        return [(Edge(row["id"], row["src"], row["dst"], row["type"], row["kind"], row["weight"],
                      row["method"], row["created_at"]), self.require(row[target])) for row in rows.fetchall()]


class BoundReads:
    """ProjectGraph-shaped reads through one GraphStore's own connection.

    For a caller that must decide and write in one protected transaction:
    no read-batch cache, no snapshot of its own and no second transaction,
    so every read sees what that transaction's commit-order lock admits.
    """

    def __init__(self, store):
        self.store = store

    def get(self, node_id):
        return self.store.get(node_id)

    def require(self, node_id):
        return self.store.require(node_id)

    def verify(self, node_id):
        node = self.store.require(node_id)
        return content_digest(node.payload) == node.digest

    def neighbors(self, node_id, *, edge_type=None, direction="out", kind="asserted"):
        store = self.store
        return project_neighbors(store.conn, store.scope, store.project, node_id,
                                 edge_type=edge_type, direction=direction, kind=kind)

    def mission_rows(self, *, mission_id, states=None, repository_root=None, bound=None, limit=None,
                     tolerate_missing=False):
        """One Mission's canonical row (id and state), as PostgresMissionRows reads it."""
        if states or repository_root is not None or bound is not None or limit not in (None, 1):
            raise ValueError("storage.bound_mission_read_unsupported")
        store = self.store
        return [dict(row) for row in store.conn.execute(
            "SELECT id AS mission_id,state,version AS workflow_version FROM missions "
            "WHERE workspace_id=%s AND project_id=%s AND id=%s AND graph_present",
            (store.scope.workspace, store.project, mission_id))]
