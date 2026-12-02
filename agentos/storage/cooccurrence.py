"""Scoped native settlement of the existing bounded, non-authoritative cache."""

from agentos import cooccurrence as scoring
from agentos.graph import Edge
from agentos.ids import utc_now
from .database import StorageError, require_project
from .graph import GraphStore, NODE_COLUMNS, _edge, _node, project_neighbors, project_neighbors_many
from .derived_cache import reset


class _SettlementGraph(GraphStore):
    # Missions in one window share proposers, supersedes chains and Ideas, so
    # each relation and node is read once per instance. One instance lives for
    # one read snapshot or writer transaction; nothing outlives it. A derived
    # edge written through it drops its endpoint relations so caps see it.
    def __init__(self, *args, **options):
        super().__init__(*args, **options)
        self._relations, self._nodes = {}, {}

    def nodes_of_type(self, type, *, limit, newest_first=False):
        if newest_first:
            raise ValueError("storage.cooccurrence_order_invalid")
        nodes = super().nodes_of_type(type, limit=limit)
        self._nodes.update((node.id, node) for node in nodes)
        self.prime_lineage([identity for identity, node in self._nodes.items() if node.type == 'Mission'])
        return nodes

    def _load_relations(self, identities, edge_type, direction):
        options = dict(edge_type=edge_type, direction=direction, kind='asserted')
        rows = project_neighbors_many(self.conn, self.scope, self.project, identities,
                                      edge_type=edge_type, direction=direction)
        for identity, pairs in rows.items():
            self._relations[(identity, tuple(sorted(options.items())))] = pairs
            self._nodes.update((node.id, node) for _, node in pairs)
        return [node for pairs in rows.values() for _, node in pairs]

    def prime_lineage(self, identities):
        pending = {node.id for node in self._load_relations(identities, 'proposes', 'in')
                   if node.type == 'Conversation'}
        seen = set()
        while pending:
            seen.update(pending)
            linked = [node for direction in ('out', 'in')
                      for node in self._load_relations(sorted(pending), 'supersedes', direction)]
            self._load_relations(sorted(pending), 'derived_from', 'out')
            pending = {node.id for node in linked if node.type == 'Conversation'} - seen

    def prime_derived(self, identities):
        # The scorer counts only METHOD edges. A constant reset boundary lets
        # PostgreSQL skip retained older epochs before checking their endpoints.
        identities = list(dict.fromkeys(identities))
        prefix = f'derived-cache:{self.project}'
        through = self.conn.execute(
            "WITH cache AS MATERIALIZED (SELECT DISTINCT ON(stream) "
            "convert_from(body,'UTF8')::jsonb->'payload' AS payload FROM journal "
            "WHERE workspace_id=%s AND project_id=%s AND kind=%s AND stream>=%s AND stream<%s "
            "ORDER BY stream,version DESC) SELECT coalesce((SELECT (payload->>'through_edge')::bigint "
            "FROM cache WHERE payload->>'method'=%s),0) AS through_edge",
            (self.scope.workspace, self.project, 'graph.derived_cache_reset', prefix + ':', prefix + ';',
             scoring.METHOD)).fetchone()['through_edge']
        rows = self.conn.execute(
            "SELECT e.* FROM graph_edges e "
            "JOIN graph_nodes s ON s.workspace_id=e.workspace_id AND s.project_id=e.project_id AND s.id=e.src "
            "JOIN graph_nodes d ON d.workspace_id=e.workspace_id AND d.project_id=e.project_id AND d.id=e.dst "
            "WHERE e.workspace_id=%s AND e.project_id=%s AND e.kind='derived' AND e.type='derived_from' AND e.method=%s "
            "AND (e.src=ANY(%s) OR e.dst=ANY(%s)) AND e.id>%s ORDER BY e.id",
            (self.scope.workspace, self.project, scoring.METHOD, identities, identities, through)).fetchall()
        missing = {row[side] for row in rows for side in ('src', 'dst')} - self._nodes.keys()
        for row in self.conn.execute(f'SELECT {NODE_COLUMNS} FROM graph_nodes '
                'WHERE workspace_id=%s AND project_id=%s AND id=ANY(%s)',
                (self.scope.workspace, self.project, list(missing))):
            self._nodes[row['id']] = _node(row)
        outgoing, incoming = {identity: [] for identity in identities}, {identity: [] for identity in identities}
        for row in rows:
            edge = _edge(row)
            if edge.src in outgoing:
                outgoing[edge.src].append((edge, self._nodes[edge.dst]))
            if edge.dst in incoming:
                incoming[edge.dst].append((edge, self._nodes[edge.src]))
        options = tuple(sorted(dict(edge_type='derived_from', direction='both', kind='derived').items()))
        for identity in identities:
            self._relations[(identity, options)] = outgoing[identity] + incoming[identity]

    def neighbors(self, node_id, **options):
        key = (node_id, tuple(sorted(options.items())))
        if key not in self._relations:
            self._relations[key] = project_neighbors(self.conn, self.scope, self.project, node_id, **options)
        return list(self._relations[key])

    def require(self, node_id):
        if node_id not in self._nodes:
            self._nodes[node_id] = super().require(node_id)
        return self._nodes[node_id]

    def put_edge(self, *args, **options):
        edge = super().put_edge(*args, **options)
        for key in list(self._relations):
            if key[0] in (edge.src, edge.dst):
                del self._relations[key]
        return edge


def settle_mission(graph, mission_id):
    # No process-memory index can grant a cross-principal cached read, so the
    # 500-Mission candidate window is rewarmed on every settlement. That read
    # takes tens of seconds on a busy project and runs in a read snapshot,
    # never under the workspace writer lock that the effect lease renewer and
    # every other writer wait on (2026-10-12: a 37s hold timed out the renewer
    # and failed the effect after its cache had committed). Only the cheap
    # settlement itself runs under the lock, so endpoint caps and insertions
    # still serialize with other settlements. A mission committed after the
    # snapshot is not a candidate here; its own settlement links the pair.
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        snapshot = _SettlementGraph(conn, graph.scope, graph.project, project_only=True)
        _require_mission(snapshot, mission_id)
        state = scoring._warm_state(snapshot)
    with graph.transaction() as transaction:
        scoped = _SettlementGraph(transaction.conn, graph.scope, graph.project, project_only=True)
        scoped.prime_lineage([mission_id])
        scoped.prime_derived([*state.tokens, mission_id])
        return scoring._settle_locked(scoped, state, _require_mission(scoped, mission_id))


def _require_mission(scoped, mission_id):
    mission = scoped.require(mission_id)
    if mission.type != "Mission":
        raise StorageError("storage.cooccurrence_mission_required")
    return mission


class _SettlementPlan:
    """Stage only the incremental derived edges, retaining existing caps."""

    def __init__(self, graph):
        self.graph, self.edges = graph, []

    def neighbors(self, node_id, **options):
        rows = self.graph.neighbors(node_id, **options)
        if options == dict(edge_type='derived_from', direction='both', kind='derived'):
            rows += [(edge, self.graph.require(edge.dst if edge.src == node_id else edge.src))
                     for edge in self.edges if node_id in (edge.src, edge.dst)]
        return rows

    def put_edge(self, src, dst, type, *, kind, method, weight):
        if (type, kind, method) != ('derived_from', 'derived', scoring.METHOD):
            raise StorageError('storage.cooccurrence_staging_effect_invalid')
        self.edges.append(Edge(len(self.edges) + 1, src, dst, type, kind, weight, method, ''))


def prepare_settlement(graph, mission_id):
    """Read and score without occupying the workspace writer lock."""
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        source = _source(conn, graph)
        scoped = _SettlementGraph(conn, graph.scope, graph.project, project_only=True)
        mission = _require_mission(scoped, mission_id)
        state = scoring._warm_state(scoped)
        scoped.prime_derived([*state.tokens, mission_id])
        plan = _SettlementPlan(scoped)
        result = scoring._settle_locked(plan, state, mission)
        return source, tuple(plan.edges), result


def publish_settlement(transaction, graph, source, edges):
    """A caller may commit the exact cache additions with its own receipt."""
    if _source(transaction.conn, graph) != source:
        raise StorageError('storage.cooccurrence_source_changed')
    for edge in edges:
        transaction.put_edge(edge.src, edge.dst, edge.type, kind=edge.kind,
                             method=edge.method, weight=edge.weight)


class _Replacement:
    """Scoring's bounded, initially empty cache; never writes to PostgreSQL."""

    def __init__(self, missions, tokens):
        self.missions, self.tokens = missions, tokens
        self.nodes = {mission.id: mission for mission in missions}
        self.edges, self.adjacency = [], {mission.id: [] for mission in missions}

    def neighbors(self, node_id, **options):
        if options != dict(edge_type='derived_from', direction='both', kind='derived'):
            raise ValueError('storage.cooccurrence_staging_traversal_invalid')
        return self.adjacency[node_id]

    def put_edge(self, src, dst, type, *, kind, method, weight):
        edge = Edge(len(self.edges) + 1, src, dst, type, kind, weight, method, '')
        self.edges.append(edge)
        self.adjacency[src].append((edge, self.nodes[dst]))
        self.adjacency[dst].append((edge, self.nodes[src]))

    def score(self):
        state = scoring._IndexState()
        state.tokens.update(self.tokens)
        for mission in self.missions:
            scoring._settle_locked(self, state, mission)


def _source(conn, graph):
    # Project-local append positions include linked text and concurrent derived
    # settlements. Empty resets also matter; unrelated job writes do not.
    return conn.execute(
        'SELECT (SELECT coalesce(max(source_order),0) FROM graph_nodes WHERE workspace_id=%s AND project_id=%s) AS nodes,'
        '(SELECT coalesce(max(id),0) FROM graph_edges WHERE workspace_id=%s AND project_id=%s) AS edges,'
        '(SELECT coalesce(max(version),-1) FROM journal WHERE workspace_id=%s AND stream=%s) AS reset',
        (graph.scope.workspace, graph.project, graph.scope.workspace, graph.project,
         graph.scope.workspace, f'derived-cache:{graph.project}:{scoring.METHOD}')).fetchone()


def _prepare(graph):
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        require_project(conn, graph.scope, graph.project)
        source = _source(conn, graph)
        scoped = _SettlementGraph(conn, graph.scope, graph.project, project_only=True)
        missions = scoped.nodes_of_type('Mission', limit=scoring._MISSION_LIMIT)
        tokens = {mission.id: frozenset(scoring.matchable_tokens(scoped, mission)) for mission in missions}
    return source, _Replacement(missions, tokens)


def _publish(transaction, replacement):
    # The fenced snapshot has already established these immutable endpoints in
    # this project. Derived edges carry no asserted commitment or journal fact.
    # Batch their appends and advance the same graph head once; the surrounding
    # transaction makes the reset, all edges, and head visible together.
    head = transaction._heads()
    reset(transaction, scoring.METHOD)
    created = utc_now()
    with transaction.conn.cursor() as cursor:
        cursor.executemany('INSERT INTO graph_edges(workspace_id,project_id,id,src,dst,type,kind,weight,method,created_at,commitment,chain_hash) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
            [(transaction.scope.workspace, transaction.project, head['edge_position'] + index,
              edge.src, edge.dst, edge.type, edge.kind, edge.weight, edge.method, created, None, None)
             for index, edge in enumerate(replacement.edges, 1)])
    transaction.conn.execute('UPDATE graph_heads SET edge_position=edge_position+%s WHERE workspace_id=%s',
                             (len(replacement.edges), transaction.scope.workspace))


def rebuild(graph):
    # Neither source reads nor scoring hold the workspace writer lock needed by
    # job reconciliation and workers. A changed source retries once, then fails
    # without hiding the prior cache or publishing an obsolete replacement.
    for _ in range(2):
        source, replacement = _prepare(graph)
        replacement.score()
        with graph.transaction() as transaction:
            if _source(transaction.conn, graph) != source:
                continue
            _publish(transaction, replacement)
            return len(replacement.edges)
    raise StorageError('storage.cooccurrence_source_changed')
