"""Append-only Idea retirement under the native workspace writer lock."""

from contextlib import contextmanager

from agentos.errors import ServiceError
from agentos.graph import GraphError
from agentos.idea_queue import IdeaQueue, repository_root
from agentos.idea_requirements import remaining
from .database import StorageError, _held, _remember, require_project
from .graph import GraphStore, NODE_COLUMNS, _node, project_neighbors


def require_complete(tx):
    # Legacy imports can contain cross-project supersession/planning links.
    # Until those links have a project-closure constraint, partial visibility
    # cannot establish that a retirement is free of hidden claims.
    if _held(tx.conn, ("visibility-complete",)):
        return
    if not tx.conn.execute("SELECT workspace_visibility_complete() AS complete").fetchone()["complete"]:
        raise StorageError("storage.idea_visibility_incomplete")
    # One outermost read snapshot sees one answer; any other transaction asks again.
    if getattr(tx.conn, "_agentos_read_snapshot", False):
        _remember(tx.conn, ("visibility-complete",))


def component(tx, idea_id, *, facts=None):
    if facts is None:
        require_complete(tx)
        from .lifecycle_reads import component as complete_component
        return complete_component(tx, idea_id)
    pending, nodes, older = [idea_id], {}, set()
    while pending:
        identity = pending.pop()
        if identity in nodes:
            continue
        node = facts.require(identity)
        if node.type != "Idea":
            raise ServiceError("idea.lifecycle_invalid", identity)
        nodes[identity] = node
        edges = facts.lifecycle_edges(identity)
        for edge in edges:
            if {edge["project_id"], edge["source_project"], edge["target_project"]} != {tx.project}:
                raise StorageError("storage.idea_lifecycle_project_mismatch")
            older.add(edge["dst"])
            pending.extend((edge["src"], edge["dst"]))
    return nodes, older


def lifecycle(tx, idea_id, *, facts=None):
    nodes, older = component(tx, idea_id, facts=facts)
    heads = [node for identity, node in nodes.items() if identity not in older]
    if len(heads) != 1:
        raise ServiceError("idea.lifecycle_conflict", idea_id)
    return heads[0], set(nodes)


def active_job(tx, ids, *, exempt_job_id=None, facts=None, association_type="idea"):
    if facts is not None:
        return facts.active_job(ids, exempt_job_id)
    # Full visibility is established by lifecycle(). Include claims in every
    # project: an imported misbound job is a blocker, not permission to retire.
    return tx.conn.execute("SELECT j.id,a.status FROM jobs j LEFT JOIN job_attempts a ON a.workspace_id=j.workspace_id "
        "AND a.job_id=j.id AND a.attempt=j.current_attempt WHERE j.workspace_id=%s "
        "AND j.association_type=%s AND j.association_id=ANY(%s) "
        "AND (%s::text IS NULL OR j.id<>%s) AND (a.status IS NULL OR a.status NOT IN ('done','error')) LIMIT 1",
        (tx.scope.workspace, association_type, list(ids), exempt_job_id, exempt_job_id)).fetchone()


@contextmanager
def _reading(graph):
    """A walk's own snapshot connection, or a transaction checked for reading the project."""
    from .read_batch import pinned
    if (conn := pinned(graph)) is not None:
        yield conn
        return
    with graph.database.transaction(graph.scope, snapshot=not graph.database.transaction_active) as conn:
        require_project(conn, graph.scope, graph.project)
        yield conn


def read_lifecycle(graph, idea_id):
    with _reading(graph) as conn:
        try:
            return lifecycle(GraphStore(conn, graph.scope, graph.project, project_only=True), idea_id)
        except GraphError as exc:
            # An unknown Idea is idea.not_found, as the SQLite read reports it.
            if exc.code == "graph.node_missing" and exc.detail == idea_id:
                raise ServiceError("idea.not_found", idea_id) from None
            raise


def read_active_job(graph, ids, *, exempt_job_id=None):
    with _reading(graph) as conn:
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        require_complete(tx)
        row = active_job(tx, ids, exempt_job_id=exempt_job_id)
        return {"job_id": row["id"], "status": row["status"] or "invalid"} if row else None


def planning_conversation(tx, ids):
    return tx.conn.execute("SELECT 1 FROM graph_edges e JOIN graph_nodes n "
        "ON n.workspace_id=e.workspace_id AND n.id=e.src WHERE e.workspace_id=%s "
        "AND e.dst=ANY(%s) AND e.kind='asserted' AND e.type='derived_from' AND n.type='Conversation' LIMIT 1",
        (tx.scope.workspace, list(ids))).fetchone()


def settlement_queue(tx, recovery_check=None):
    from .idea_planning_claims import IdeaGraph
    from .query_pages import complete_rows

    class SettlementGraph(IdeaGraph):
        def __init__(self, source):
            super().__init__(source)
            self._nodes, self._relations, self._validated = {}, {}, set()

        def get(self, identity):
            if identity not in self._nodes:
                node = super().get(identity)
                if node is not None:
                    self._nodes[identity] = node
                return node
            return self._nodes[identity]

        def neighbors(self, identity, **options):
            # Check every endpoint before the project-filtered traversal.
            if identity not in self._validated:
                rows = complete_rows(self.conn,
                    "SELECT src,dst,project_id FROM graph_edges WHERE workspace_id=%s "
                    "AND kind='asserted' AND (src=%s OR dst=%s)",
                    (self.scope.workspace, identity, identity))
                for row in rows:
                    if row["project_id"] != self.project:
                        raise StorageError("storage.idea_lifecycle_project_mismatch")
                    self.require(row["src"])
                    self.require(row["dst"])
                self._validated.add(identity)
            key = identity, tuple(sorted(options.items()))
            if key not in self._relations:
                self._relations[key] = super().neighbors(identity, **options)
            return list(self._relations[key])

        def put_edge(self, *args, **options):
            result = super().put_edge(*args, **options)
            self._relations.clear()
            self._validated.clear()
            return result

        def iter_type(self, kind, *, newest_first=True):
            order = 'DESC' if newest_first else 'ASC'
            rows = complete_rows(self.conn,
                f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s "
                f"AND project_id=%s AND type=%s ORDER BY id {order}",
                (self.scope.workspace, self.project, kind))
            yield from map(_node, rows)

    bounded = SettlementGraph(tx)
    def mission_row(identity):
        return tx.conn.execute(
            "SELECT state,run_id,version,blocked_reason FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
            (tx.scope.workspace, tx.project, identity)).fetchone()
    queue = IdeaQueue(bounded, mission_row=mission_row, recovery_check=recovery_check)
    queue.resolve_lifecycle = lambda identity: lifecycle(tx, identity)
    queue.active_planning_job_for = lambda ids, **options: active_job(tx, ids, **options)
    return queue


def retire_current(tx, idea_id, reason, *, actor, evidence=None, authority_sha=None, exempt_job_id=None,
                   expected_head=None, reject_conversation=False, recovery_check=None):
    if not isinstance(reason, str) or not reason.strip():
        raise ServiceError("idea.retire.reason_required")
    head, ids = lifecycle(tx, idea_id)
    if head.payload.get("status") == "retired":
        raise ServiceError("idea.already_retired", idea_id)
    if expected_head is not None and (head.id != expected_head or head.payload.get("status") != "queued"):
        raise ServiceError("queue_groom_retirement.idea_changed", idea_id)
    if expected_head is not None and remaining(head.payload):
        # Grooming never retires an Idea with open requirements.
        raise ServiceError("idea.requirements_open", remaining(head.payload))
    if active_job(tx, ids, exempt_job_id=exempt_job_id):
        raise ServiceError("idea.planning_active", idea_id)
    queue = settlement_queue(tx, recovery_check)
    if exempt_job_id is None and queue._settlement_active_job(ids, allow_branches=True):
        raise ServiceError("idea.planning_active", idea_id)
    if queue.has_live_family_mission(ids, allow_branches=True):
        raise ServiceError("idea.mission_active", idea_id)
    if reject_conversation and planning_conversation(tx, ids):
        raise ServiceError("idea.planning_active", idea_id)
    return queue._append_retirement(head, reason, actor, evidence, authority_sha)


def retire(graph, idea_id, reason, *, actor, planning_job_id=None, evidence=None, authority_sha=None):
    # The PlanningAttempt graph checks its exact token and selected attempt
    # before and after this transaction; matching a job id alone is insufficient.
    if planning_job_id is not None and (graph._planning_attempt is None or graph._planning_attempt.job_id != planning_job_id):
        raise StorageError("storage.planning_attempt_mismatch")
    with graph.transaction() as tx:
        return retire_current(tx, idea_id, reason, actor=actor, exempt_job_id=planning_job_id,
                              evidence=evidence, authority_sha=authority_sha,
                              recovery_check=getattr(graph, "_idea_recovery_check", None))


def requeue_delivered(graph, idea_id, mission_id, state):
    """Record a merge's delivery; the Idea returns to the queue while any stay open."""
    with graph.transaction() as tx:
        head, ids = lifecycle(tx, idea_id)
        queue = settlement_queue(tx, getattr(graph, "_idea_recovery_check", None))
        return queue._record_delivery(head, ids, mission_id, state)


def defer_requirements(graph, idea_id, ids, reason, actor):
    """Defer open requirements of a queued Idea, visibly and with a reason."""
    with graph.transaction() as tx:
        head, ids_ = lifecycle(tx, idea_id)
        queue = settlement_queue(tx, getattr(graph, "_idea_recovery_check", None))
        return queue._append_defer(head, ids, reason, actor, ids_)


def settle_terminal_mission(graph, mission_id, *, expected_state, blocked_reason,
                            expected_head=None, expected_digest=None, recovery_check=None):
    from agentos.intent_trace import resolve_origin_idea
    mission = graph.get(mission_id)
    idea = resolve_origin_idea(graph, mission) if mission else None
    if idea is None:
        return None
    observed, _ = read_lifecycle(graph, idea.id)
    if observed.payload.get("status") != "planning":
        # Only a planning head settles, and heads only append: skip the write
        # transaction. Startup reconcile held the commit-order lock 2-25 s per
        # already-settled mission, timing out every other writer (2026-10-14).
        return None
    check = recovery_check or getattr(graph, "_idea_recovery_check", None)
    expected = dict(expected_state=expected_state, expected_head=expected_head or observed.id,
                    expected_digest=expected_digest or observed.digest)
    # Decide in a read snapshot first. Almost every candidate stays unsettled,
    # and deciding under the writer lock held it about 20 s per mission, 7-9
    # minutes per core startup (2026-10-15). The writer re-checks below.
    try:
        with graph.database.read_snapshot(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
            snapshot = GraphStore(conn, graph.scope, graph.project, project_only=True)
            require_complete(snapshot)
            if settlement_queue(snapshot, check)._settlement_ready(mission_id, idea.id, **expected) is None:
                return None
    except StorageError as exc:
        if str(exc) != "storage.read_snapshot_write_forbidden":
            raise
        # A check that must write is decided by the writer, as before.
    with graph.transaction() as tx:
        require_complete(tx)
        return settlement_queue(tx, check)._settle_current(
            mission_id, idea.id, blocked_reason=blocked_reason, **expected)


def require_project_edges(conn, scope, project, code, *, types=(), anchor=None):
    """Raise ``code`` when an asserted edge crosses ``project``.

    The anchored form, ``anchor=(identity, relation, direction)``, checks one
    node's edges of one type through the endpoint index. The workspace form
    checks edges of ``types`` that touch ``project``. It reads only the edges
    schema version 34 flagged as written (query_foreign), not every edge in
    the workspace.
    """
    joins = ("JOIN graph_nodes s ON s.workspace_id=e.workspace_id AND s.id=e.src "
             "JOIN graph_nodes d ON d.workspace_id=e.workspace_id AND d.id=e.dst ")
    if anchor is None:
        # Materialized, the flagged edges are read once through their partial
        # index, whichever join order the planner picks for the endpoints.
        query = ("WITH e AS MATERIALIZED (SELECT * FROM graph_edges WHERE workspace_id=%s AND query_foreign "
                 "AND kind='asserted' AND type=ANY(%s)) SELECT 1 FROM e " + joins +
                 "WHERE (s.project_id=%s OR d.project_id=%s OR e.project_id=%s) "
                 "AND (s.project_id<>%s OR d.project_id<>%s OR e.project_id<>%s) LIMIT 1")
        params = (scope.workspace, list(types), *(project,) * 6)
    else:
        identity, relation, direction = anchor
        column = "src" if direction == "out" else "dst"
        query = ("SELECT 1 FROM graph_edges e " + joins +
                 f"WHERE e.workspace_id=%s AND e.{column}=%s AND e.type=%s AND e.kind='asserted' "
                 "AND (e.project_id<>%s OR s.project_id<>%s OR d.project_id<>%s) LIMIT 1")
        params = (scope.workspace, identity, relation, project, project, project)
    if conn.execute(query, params).fetchone():
        raise StorageError(code)


def decision_targets(tx, decision_id, relation, direction):
    require_complete(tx)
    require_project_edges(tx.conn, tx.scope, tx.project, "storage.groom_decision_project_mismatch",
                          anchor=(decision_id, relation, direction))
    return [node for _, node in project_neighbors(tx.conn, tx.scope, tx.project, decision_id,
                                                edge_type=relation, direction=direction)]
