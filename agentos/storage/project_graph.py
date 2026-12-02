"""Project-bound graph and mission reads for service consumers.

No operational SQL connection is exposed. Oversized legacy-style traversals
refuse rather than silently returning an incomplete authority-bearing graph.
"""

from .query_pages import complete_rows
from contextlib import contextmanager
from datetime import datetime
import threading

from agentos.graph import Graph, GraphError, _node, NODE_TYPES
from .database import StorageError, project_snapshot, require_project
from .graph import GraphStore, project_neighbors, NODE_COLUMNS
from .mission_rows import PostgresMissionRows
from .queue import QueueStore
from .integrity import IntegrityReader
from .conversations import _root
from .planning import PlanningStore
from .read_batch import found, invalidate, keep, lookup, pinned, remember


def nodes_by_id(graph, node_ids):
    """``{id: Node}`` for the ids that exist: one batched read on a native graph."""
    if isinstance(graph, ProjectGraph):
        return graph.get_many(node_ids)
    fetched = {node_id: graph.get(node_id) for node_id in dict.fromkeys(node_ids)}
    return {node_id: node for node_id, node in fetched.items() if node is not None}


class ProjectGraph:
    def __init__(self, database, scope, project, *, planning_attempt=None, blobs=None):
        self.database, self.scope, self.project = database, scope, project
        # Same in-process serialization the legacy Graph offers: callers that
        # read then write under ``graph.lock`` keep that guarantee here.
        # Durability and cross-process ordering stay transactional.
        self.lock = threading.RLock()
        self.blobs = blobs
        self._planning_attempt = planning_attempt
        self._integrity = IntegrityReader(self)
        self.owns_database = False

    def close(self):
        if self.owns_database:
            self.database.close()

    def mutation_token(self):
        return self._integrity.token()

    def project_mutation_token(self):
        """Three indexed tips; another project's traffic cannot invalidate it."""
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            bound = (self.scope.workspace, self.project)
            row = conn.execute("SELECT "
                "(SELECT coalesce(max(position),0) FROM journal WHERE workspace_id=%s AND project_id=%s) AS journal,"
                "(SELECT coalesce(max(source_order),0) FROM graph_nodes WHERE workspace_id=%s AND project_id=%s) AS nodes,"
                "(SELECT coalesce(max(id),0) FROM graph_edges WHERE workspace_id=%s AND project_id=%s) AS edges",
                bound * 3).fetchone()
            return row['journal'], row['nodes'], row['edges']

    def verify_integrity(self):
        return self._integrity.read(refresh=True)

    def verify(self, node_id):
        from agentos.ids import content_digest
        node = self.require(node_id)
        return content_digest(node.payload) == node.digest

    def recent(self, *, limit=25):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('storage.invalid_page_size')
        from .query_documents import read_scope
        with read_scope(self) as conn:
            return [_node(row) for row in conn.execute(f'SELECT {NODE_COLUMNS} FROM graph_nodes '
                'WHERE workspace_id=%s AND project_id=%s ORDER BY id DESC LIMIT %s',
                (self.scope.workspace, self.project, limit))]

    def mission_events(self, **options):
        from .graph_window import mission_events
        return mission_events(self, **options)

    def chain_info(self, node_ids):
        return self._integrity.nodes(node_ids)

    def last_verified_integrity(self):
        return self._integrity.read()

    def last_verified_chain(self):
        return self.last_verified_integrity()

    def current_integrity(self):
        """Proof at the current token; extends the cached scan over appended rows."""
        return self._integrity.current()

    def integrity_observation(self):
        return self._integrity.observation()

    def snapshot_integrity(self, conn):
        """``(report, token)`` proven inside the caller's read snapshot."""
        return self._integrity.snapshot(conn)

    def schedule_integrity_observation(self):
        self._integrity.schedule()

    @property
    def cache_identity(self):
        # Checked once per request batch, not on every cached-view lookup.
        return remember(self, ("cache_identity",), self._checked_identity)

    def _checked_identity(self):
        # A cached view must not outlive a membership or principal revocation.
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project)
        return ("postgres", self.database.cache_identity, self.scope.workspace, self.scope.principal, self.project)

    @contextmanager
    def transaction(self):
        invalidate(self)
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project, write=True)
            yield GraphStore(conn, self.scope, self.project, project_only=True)

    @contextmanager
    def _reading(self):
        """A connection checked for reading this project: a walk's own, or a new snapshot."""
        if (conn := pinned(self)) is not None:
            yield conn
            return
        with project_snapshot(self.database, self.scope, self.project) as conn:
            yield conn

    def get(self, node_id):
        if found(known := lookup(self, "node", node_id)):
            return known
        with self._reading() as conn:
            return keep(self, "node", node_id,
                        GraphStore(conn, self.scope, self.project, project_only=True).get(node_id))

    def require(self, node_id):
        return Graph.require(self, node_id)

    def get_many(self, node_ids):
        """``{id: Node}`` for the ids that exist, in one snapshot."""
        known, wanted = {}, []
        for node_id in dict.fromkeys(node_ids):
            node = lookup(self, "node", node_id)
            if found(node):
                known[node_id] = node
            else:
                wanted.append(node_id)
        if wanted:
            with self._reading() as conn:
                fetched = GraphStore(conn, self.scope, self.project, project_only=True).get_many(wanted)
            for node_id in wanted:
                known[node_id] = keep(self, "node", node_id, fetched.get(node_id))
        return {node_id: node for node_id, node in known.items() if node is not None}

    def put_node(self, type, payload, provenance, **options):
        with self.transaction() as graph:
            return graph.put_node(type, payload, provenance, **options)

    def put_edge(self, src, dst, type, **options):
        with self.transaction() as graph:
            return graph.put_edge(src, dst, type, **options)

    def mission_rows(self, **filters):
        # Only the one-Mission read a batch prefetches; any other filter reads.
        if filters.get("limit") == 1 and isinstance(filters.get("mission_id"), str) and not any(
                value for name, value in filters.items() if name not in ("mission_id", "limit", "tolerate_missing")):
            if found(known := lookup(self, "mission_row", filters["mission_id"])):
                return known
        return PostgresMissionRows(self.database, self.scope, self.project).read(**filters)

    def mission_count(self, *, repository_root=None):
        from .query_documents import available, read_scope

        with read_scope(self) as conn:
            if repository_root is None or available(conn, self.scope, self.project, 'Mission'):
                return conn.execute("SELECT count(*) AS n FROM missions WHERE workspace_id=%s AND project_id=%s "
                    "AND graph_present AND (%s::text IS NULL OR graph_repository_root=%s)",
                    (self.scope.workspace, self.project, repository_root, repository_root)).fetchone()['n']
            return self._legacy_mission_count(repository_root)

    def _legacy_mission_count(self, repository_root):
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            return conn.execute("SELECT count(*) AS n FROM missions m JOIN graph_nodes n "
                                "ON n.workspace_id=m.workspace_id AND n.project_id=m.project_id AND n.id=m.id "
                                "WHERE m.workspace_id=%s AND m.project_id=%s "
                                "AND (%s::text IS NULL OR convert_from(n.payload,'UTF8')::jsonb #>> '{repository,root}'=%s)",
                                (self.scope.workspace, self.project, repository_root, repository_root)).fetchone()["n"]

    def closed_without_merge_runs(self, run_ids):
        from .query_documents import available, read_scope

        with read_scope(self) as conn:
            indexed = available(conn, self.scope, self.project, 'Receipt')
            document = 'r.query_payload' if indexed else "convert_from(r.payload,'UTF8')::jsonb"
            narrow = ("AND r.query_effect=md5('pull_request_closed') "
                      "AND r.query_run=ANY(SELECT md5(value) FROM unnest(%s::text[]) value) " if indexed else '')
            rows = list(complete_rows(conn, f"SELECT DISTINCT {document}->>'run' AS run_id "
                "FROM graph_nodes r JOIN graph_edges e ON e.workspace_id=r.workspace_id AND e.project_id=r.project_id "
                "AND e.src=r.id AND e.type='receipt_of' AND e.kind='asserted' "
                "JOIN graph_nodes p ON p.workspace_id=r.workspace_id AND p.project_id=r.project_id AND p.id=e.dst AND p.type='PullRequest' "
                "JOIN graph_edges d ON d.workspace_id=r.workspace_id AND d.project_id=r.project_id AND d.dst=p.id "
                f"AND d.src={document}->>'run' AND d.type='delivered_as' AND d.kind='asserted' "
                "WHERE r.workspace_id=%s AND r.project_id=%s AND r.type='Receipt' "
                + narrow + f"AND {document}->>'run'=ANY(%s) "
                f"AND {document}->>'effect'='pull_request_closed' "
                f"AND {document}->>'pull_request_state'='CLOSED' "
                f"AND {document}->'merged'='false'::jsonb",
                (self.scope.workspace, self.project, *([list(run_ids)] if indexed else []), list(run_ids))))
            return {row["run_id"] for row in rows}

    def approved_mission_ids(self):
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            rows = list(complete_rows(conn, "SELECT id FROM missions WHERE workspace_id=%s AND project_id=%s "
                                "AND state='APPROVED' ORDER BY id ",
                                (self.scope.workspace, self.project)))

            return [row["id"] for row in rows]

    def conversation_root(self, revision):
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            return _root(conn, self.scope, self.project, revision)

    def absorb_planner_view(self, root, view, at):
        # Native history records database time within the adoption transaction.
        return PlanningStore(self).absorb(root, view)

    def claim_planning_retry(self, job_id, retry_class, trigger, *, limit):
        if self._planning_attempt is None:
            return False
        return self._planning_attempt.reserve_retry(job_id, retry_class, trigger, limit=limit)

    def enter_queue(self, mission_id, at):
        return QueueStore(self.database).change_current(self.scope, self.project, mission_id, entered_at=datetime.fromisoformat(at))

    def leave_queue(self, mission_id):
        return QueueStore(self.database).change_current(self.scope, self.project, mission_id)

    def queue_entry(self, mission_id):
        if found(known := lookup(self, "queue", mission_id)):
            return known
        return QueueStore(self.database).get(self.scope, self.project, mission_id)

    def impact_dossier_nodes(self, repository_identity, *, limit=1000):
        if type(limit) is not int or limit < 1:
            raise GraphError("graph.impact_dossier_limit_invalid")
        bound = min(limit, 1000)
        from .query_documents import available
        # A planning attempt's plain transaction takes the commit-order lock;
        # this read held it up to 21 s on the core (2026-11-10).
        with self.database.read_snapshot(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            # This runs on the spec submission path over every Evidence node.
            # Decoding each payload cost 0.8 s at idle on 4,356 rows and hit
            # the 5 s statement budget under load (2026-09-14, 12:38); the
            # generated document is already parsed and reads in 0.17 s.
            document = ("query_payload" if available(conn, self.scope, self.project, "Evidence")
                        else "convert_from(payload,'UTF8')::jsonb")
            rows = conn.execute(f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Evidence' "
                                f"AND {document}->>'format'='agentos-impact-dossier' "
                                f"AND {document} #>> '{{binding,repository_identity}}'=%s "
                                "ORDER BY id DESC LIMIT %s", (self.scope.workspace, self.project, repository_identity, bound + (limit > 1000))).fetchall()
            if limit > 1000 and len(rows) > bound:
                raise GraphError("graph.impact_dossier_limit_exceeded")
            return [_node(row) for row in rows]

    def iter_type(self, type, *, newest_first=True, **filters):
        from .node_reads import iter_select
        return iter_select(self, type, newest_first=newest_first, **filters)

    iter_events_matching = Graph.iter_events_matching
    iter_events_with_kind_prefix = Graph.iter_events_with_kind_prefix

    def nodes_of_type(self, type, *, limit=100, newest_first=True):
        if type not in NODE_TYPES:
            raise GraphError("graph.unknown_node_type", type)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise ValueError("storage.invalid_page_size")
        order = "DESC" if newest_first else "ASC"
        with self.database.read_snapshot(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            return [_node(row) for row in conn.execute(
                f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type=%s "
                f"ORDER BY id {order} LIMIT %s", (self.scope.workspace, self.project, type, limit))]

    def repository_memories(self, repository_root, *, limit):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("storage.invalid_page_size")
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            return [_node(row) for row in conn.execute(
                f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Memory' "
                "AND convert_from(payload,'UTF8')::jsonb #>> '{scope,repo_root}'=%s ORDER BY id DESC LIMIT %s",
                (self.scope.workspace, self.project, repository_root, limit))]

    def memory_for_source(self, source_id, *, kind=None):
        with self.database.transaction(self.scope) as conn:
            return GraphStore(conn, self.scope, self.project, project_only=True).memory_for_source(source_id, kind=kind)

    def receipts_for_runs(self, run_ids):
        from .query_documents import available

        run_ids = list(run_ids)
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            # A Driver advance reads its runs' Receipts. Decoding every Receipt
            # payload of the project to compare the run grows with history;
            # the run digest reaches only the candidates, and the exact
            # comparison stays on the stored document.
            indexed = available(conn, self.scope, self.project, 'Receipt')
            document = 'query_payload' if indexed else "convert_from(payload,'UTF8')::jsonb"
            narrowing = ("AND query_run=ANY(SELECT md5(value) FROM unnest(%s::text[]) value) " if indexed else '')
            rows = list(complete_rows(conn,
                f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Receipt' "
                + narrowing + f"AND {document}->>'run'=ANY(%s) ORDER BY id ",
                (self.scope.workspace, self.project, *([run_ids] if indexed else []), run_ids)))

            return [_node(row) for row in rows]

    def planning_job_nodes(self, node_type, job_id):
        if node_type not in {"Idea", "Conversation"}:
            raise GraphError("graph.planning_node_type_invalid", node_type)
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            rows = list(complete_rows(conn,
                f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type=%s "
                "AND convert_from(provenance,'UTF8')::jsonb->>'planning_job'=%s ORDER BY id DESC ",
                (self.scope.workspace, self.project, node_type, job_id)))

            return [_node(row) for row in rows]

    def produced_events(self, node_id, *, kind):
        if found(known := lookup(self, "produced", (node_id, kind))):
            return known
        if found(pairs := lookup(self, "neighbors", (node_id, "produced", "out", "asserted"))):
            # A page batch prefetched every produced neighbor; filter that
            # snapshot instead of re-reading per kind (empty kinds included),
            # in the SQL path's node-id order so batch and single reads agree.
            return sorted((node for _, node in pairs
                           if node.type == "Event" and node.payload.get("kind") == kind),
                          key=lambda node: node.id)
        from .summary_reads import _produced_rows
        with self.database.transaction(self.scope) as conn:
            require_project(conn, self.scope, self.project)
            # Read from the anchor's edges by key, never from the project's
            # Events: a flat join let the planner decode every Event payload
            # in the project (#1241). The anchor must be in this project; its
            # check is fenced (OFFSET 0) so it stays a key lookup per row
            # instead of a semi-join that scans the project's nodes.
            rows = _produced_rows(conn, self, [node_id], (
                "pair.body->>'kind'=%s AND EXISTS(SELECT 1 FROM graph_nodes anchor WHERE "
                "anchor.workspace_id=%s AND anchor.id=chosen.anchor_id AND anchor.project_id=%s OFFSET 0)"),
                (kind, self.scope.workspace, self.project), order_by='id')
            return [_node(row) for row in rows]

    def iter_events(self, *, kind, batch_size=500):
        with self.database.read_snapshot(self.scope) as conn:
            yield from GraphStore(conn, self.scope, self.project, project_only=True).iter_events(kind=kind, batch_size=batch_size)

    def events_matching(self, *, kind, action=None, result_contains=None, limit=100, newest_first=True):
        """Bounded Event-kind reads for engine observation hydration."""
        if not isinstance(kind, str) or not kind:
            raise GraphError("graph.event_filter_invalid")
        from .node_reads import select
        payload = {'kind': kind, **({'action': action} if action is not None else {})}
        if result_contains is not None:
            from .brain_reads import result_events
            return result_events(self, payload, result_contains, limit, newest_first)
        return select(self, 'Event', payload=payload, limit=limit, newest_first=newest_first)

    def events_with_kind_prefix(self, *, kind_prefix, payload_equals=None, creator=None,
                                limit=100, newest_first=True):
        from .node_reads import select
        if (not isinstance(kind_prefix, str) or not kind_prefix
                or creator is not None and (not isinstance(creator, str) or not creator)
                or type(limit) is not int or limit < 1):
            raise GraphError('graph.event_filter_invalid')
        for key in (payload_equals or {}):
            if not isinstance(key, str) or not key or not key.replace('_', 'a').isalnum():
                raise GraphError('graph.event_filter_invalid', key)
        if any(value is None for value in (payload_equals or {}).values()):
            return []  # Preserve the public equality filter's SQL NULL behavior.
        return select(self, 'Event', kind_prefix=kind_prefix, payload=payload_equals,
                      provenance={'creator': creator} if creator is not None else None,
                      limit=limit, newest_first=newest_first)

    def latest_run_receipt(self, run_id, *, effect):
        from .query_documents import available, read_scope

        with read_scope(self) as conn:
            indexed = available(conn, self.scope, self.project, 'Receipt')
            document = 'query_payload' if indexed else "convert_from(payload,'UTF8')::jsonb"
            narrowing = ("AND query_run=md5(%s) AND query_effect=md5(%s) " if indexed else '')
            row = conn.execute(
                f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Receipt' "
                + narrowing + f"AND {document}->>'run'=%s AND {document}->>'effect'=%s "
                "ORDER BY created_at DESC,id DESC LIMIT 1",
                (self.scope.workspace, self.project, *([run_id, effect] if indexed else []), run_id, effect)).fetchone()
            return _node(row) if row else None

    def authorization_status(self, authorization_id, **options):
        from .brain_reads import authorization_status
        return authorization_status(self, authorization_id, **options)

    def trust_judgment_pairs(self, **options):
        from .brain_reads import trust_judgment_pairs
        return trust_judgment_pairs(self, **options)

    def neighbors(self, node_id, *, edge_type=None, direction="out", kind="asserted"):
        if found(known := lookup(self, "neighbors", (node_id, edge_type, direction, kind))):
            return known
        with self._reading() as conn:
            return keep(self, "neighbors", (node_id, edge_type, direction, kind), project_neighbors(
                conn, self.scope, self.project, node_id, edge_type=edge_type, direction=direction, kind=kind))

    def head_of(self, node_id):
        """Graph.head_of's walk (newest incoming ``supersedes`` source at each
        step) in one snapshot: one indexed step query, not a node fetch and a
        full neighbor traversal in a transaction of its own per revision."""
        if found(known := lookup(self, "head", node_id)):
            return known
        columns = ','.join('n.' + name for name in NODE_COLUMNS.split(','))
        with self._reading() as conn:
            current = GraphStore(conn, self.scope, self.project, project_only=True).get(node_id)
            if current is None:
                raise GraphError("graph.node_not_found", node_id)
            for _ in range(64):
                newer = conn.execute(f"SELECT {columns} FROM graph_edges e JOIN graph_nodes n "
                    "ON n.workspace_id=e.workspace_id AND n.project_id=e.project_id AND n.id=e.src "
                    "WHERE e.workspace_id=%s AND e.project_id=%s AND e.dst=%s AND e.type='supersedes' "
                    "AND e.kind='asserted' ORDER BY n.id COLLATE \"C\" DESC LIMIT 1",
                    (self.scope.workspace, self.project, current.id)).fetchone()
                if newer is None:
                    return keep(self, "head", node_id, current)
                current = _node(newer)
        raise GraphError("graph.supersedes_cycle", node_id)

    def lineage(self, node_id, *, max_depth=12):
        if type(max_depth) is not int or not 1 <= max_depth <= 12:
            raise ValueError("storage.invalid_traversal")
        return Graph.lineage(self, node_id, max_depth=max_depth)
