"""Complete backlog and failure-lineage inputs for one scoped observation."""

from .query_pages import complete_rows
from agentos.errors import ServiceError
from agentos.graph import GraphError
from .database import StorageError, require_project
from .graph import GraphStore
from .idea_planning_claims import eligible
from .ideas import repository_root
from .query_documents import available


class FailureOrigins:
    """One observation's lineage inputs for the unchanged exact-origin resolver.

    Bindings without edges still use the scoped graph. Nothing survives the
    board read, so appends, workflow changes and authority changes need no
    cache invalidation protocol.
    """

    def __init__(self, graph, missions):
        from .idea_claim_facts import ClaimFacts
        self.graph = graph
        seeds = [mission.id for mission in missions]
        seeds.extend(identity for mission in missions
                     if isinstance(identity := mission.provenance.get('conversation'), str)
                     and graph.get(identity) is not None)
        with graph.database.read_snapshot(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
            facts = ClaimFacts(GraphStore(conn, graph.scope, graph.project, project_only=True), seeds)
        self.nodes = {identity: node for identity, node in facts.nodes.items()
                      if facts.projects[identity] == graph.project}
        self._neighbors = facts.neighbors

    def get(self, identity):
        return self.nodes.get(identity) or self.graph.get(identity)

    def require(self, identity):
        return self.nodes.get(identity) or self.graph.require(identity)

    def neighbors(self, identity, *, edge_type, direction='out'):
        if identity not in self.nodes:
            return self.graph.neighbors(identity, edge_type=edge_type, direction=direction)
        return self._neighbors(identity, edge_type=edge_type, direction=direction)

    def head_of(self, identity):
        """The newest incoming ``supersedes`` source at each step, as on the graph."""
        current = self.require(identity)
        for _ in range(64):
            newer = self.neighbors(current.id, edge_type='supersedes', direction='in')
            if not newer:
                return current
            current = max((node for _, node in newer), key=lambda node: node.id)
        raise GraphError('graph.supersedes_cycle', identity)


def actionable(graph, roots):
    return [{'idea_id': node.id, 'text': str(node.payload.get('text', '')),
        'repository_root': repository_root(node) or '',
        'tags': list(node.payload.get('tags') or []), 'actor': node.provenance.get('creator'), 'created_at': node.created_at}
        for node in actionable_nodes(graph, roots)]


def actionable_nodes(graph, roots):
    """Actionable queued Idea heads, newest first, from one snapshot."""
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        indexed = available(conn, graph.scope, graph.project, 'Idea')
        document = 'n.query_payload' if indexed else "convert_from(n.payload,'UTF8')::jsonb"
        heads = ("SELECT n.id FROM graph_nodes n WHERE n.workspace_id=%s AND n.project_id=%s AND n.type='Idea' "
                 "AND n.query_status=md5('queued') AND NOT EXISTS(SELECT 1 FROM graph_edges e "
                 "WHERE e.workspace_id=n.workspace_id AND e.dst=n.id AND e.kind='asserted' AND e.type='supersedes')")
        exact = (f"AND {document}->>'status'='queued' AND (%s OR coalesce({document}->>'repository_root', "
                 f"{document} #>> '{{repository,root}}')=ANY(%s)) ")
        if indexed:
            # Unsuperseded queued Ideas first, from indexes, then the exact
            # checks on those few documents: 6,319 queued revisions for 74
            # heads on the live core (112 ms decoding them all, 2026-11-25).
            rows = list(complete_rows(conn, f"WITH heads AS MATERIALIZED ({heads}) SELECT n.id FROM heads h "
                "CROSS JOIN LATERAL (SELECT n.id FROM graph_nodes n WHERE n.workspace_id=%s AND n.project_id=%s "
                f"AND n.id=h.id {exact}OFFSET 0) n ORDER BY n.id DESC",
                (graph.scope.workspace, graph.project, graph.scope.workspace, graph.project, not roots, list(roots))))
        else:
            rows = list(complete_rows(conn, "SELECT n.id FROM graph_nodes n WHERE n.workspace_id=%s AND n.project_id=%s AND n.type='Idea' "
                + exact + "AND NOT EXISTS(SELECT 1 FROM graph_edges e WHERE e.workspace_id=n.workspace_id AND e.dst=n.id "
                "AND e.kind='asserted' AND e.type='supersedes') ORDER BY n.id DESC ",
                (graph.scope.workspace, graph.project, not roots, list(roots))))

        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        from .idea_claim_facts import ClaimFacts
        facts = ClaimFacts(tx, [row['id'] for row in rows], eligibility=True) if rows else None
        result = []
        for row in rows:
            try:
                node = eligible(tx, row['id'], facts=facts)
            except ServiceError as exc:
                if exc.code not in {'idea.planning_active', 'queued_idea.already_planned'}:
                    raise
                continue
            except StorageError as exc:
                if str(exc) != 'storage.job_reconciliation_required':
                    raise
                continue
            result.append(node)
        return result
