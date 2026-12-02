"""Atomic Idea planning claims and append-only failure recovery."""

from agentos.errors import ServiceError
from agentos.idea_queue import IdeaQueue
from agentos import idea_claims
from .database import StorageError
from .graph import GraphStore, project_neighbors
from .ideas import lifecycle, active_job


class IdeaGraph(GraphStore):
    def __init__(self, tx, facts=None):
        super().__init__(tx.conn, tx.scope, tx.project, project_only=True)
        self.visited = set()
        self.facts = facts

    def neighbors(self, node_id, **options):
        pairs = (self.facts.neighbors(node_id, **options) if self.facts is not None
                 else project_neighbors(self.conn, self.scope, self.project, node_id, **options))
        self.visited.update([node_id, *(node.id for _, node in pairs)])

        return pairs

    def get(self, identity):
        # The claim check reads lifecycle revisions (idea_claims
        # ._delivery_requeue). With fetched facts it must issue no SQL.
        if self.facts is not None:
            node = self.facts.nodes.get(identity)
            return node if self.facts.projects.get(identity) == self.project else None
        return super().get(identity)

    def mission_state(self, identity):
        if self.facts is not None:
            return self.facts.states.get(identity)
        row = self.conn.execute('SELECT state FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s',
            (self.scope.workspace, self.project, identity)).fetchone()
        return row['state'] if row else None


def eligible(tx, idea_id, *, exempt_job_id=None, expected_digest=None, facts=None):
    head, identities = lifecycle(tx, idea_id, facts=facts)
    if expected_digest is not None and head.digest != expected_digest:
        # Name the current head, as the SQLite path does, so a client can
        # tell which revision to rebase onto.
        raise ServiceError('work.revision_conflict', {'revision_id': head.id, 'revision_digest': head.digest})
    if head.payload.get('status') == 'retired':
        raise ServiceError('queued_idea.retired', idea_id)
    if head.payload.get('status') != 'queued':
        raise ServiceError('queued_idea.already_planned' if head.payload.get('status') == 'planning' else 'queued_idea.not_queued', idea_id)
    unknown = facts.unknown.intersection(identities) if facts is not None else tx.conn.execute("SELECT 1 FROM job_current j JOIN job_attempts a ON a.workspace_id=j.workspace_id "
        "AND a.job_id=j.id AND a.attempt=j.current_attempt WHERE j.workspace_id=%s AND j.association_type='idea' "
        "AND j.association_id=ANY(%s) AND a.error_code='worker_outcome_unknown' LIMIT 1",
        (tx.scope.workspace, list(identities))).fetchone()
    if unknown:
        raise StorageError('storage.job_reconciliation_required')
    if active_job(tx, identities, exempt_job_id=exempt_job_id, facts=facts):
        raise ServiceError('idea.planning_active', idea_id)
    graph = IdeaGraph(tx, facts)
    if idea_claims.has_live_mission_claim(graph, identities, graph.mission_state):
        raise ServiceError('queued_idea.already_planned', idea_id)
    return head


def claim(graph, idea_id, job_id):
    if graph._planning_attempt is None or graph._planning_attempt.job_id != job_id:
        raise StorageError('storage.planning_attempt_required')
    with graph.transaction() as tx:
        queued = eligible(tx, idea_id, exempt_job_id=job_id)
        planning = tx.put_node('Idea', {**dict(queued.payload), 'status': 'planning'},
            {'creator': str(graph.scope.principal), 'planning_job': job_id})
        tx.put_edge(planning.id, queued.id, 'supersedes')
        return queued, planning


def claim_submitted(graph, text, repo_root, job_id):
    """Write a directly submitted Idea in the queue's shape, already claimed.

    The queued Idea and its planning claim commit together, so no other
    planner can take it first. A retry of the same job claims the lifecycle
    its first attempt wrote instead of writing a second Idea.
    """
    if graph._planning_attempt is None or graph._planning_attempt.job_id != job_id:
        raise StorageError('storage.planning_attempt_required')
    written = graph.planning_job_nodes('Idea', job_id)
    if written:
        return claim(graph, written[-1].id, job_id)
    actor = str(graph.scope.principal)
    with graph.transaction() as tx:
        queued = tx.put_node('Idea', {'text': text, 'repository_root': repo_root, 'tags': [], 'status': 'queued'},
            {'creator': actor, 'planning_job': job_id})
        planning = tx.put_node('Idea', {**dict(queued.payload), 'status': 'planning'},
            {'creator': actor, 'planning_job': job_id})
        tx.put_edge(planning.id, queued.id, 'supersedes')
        return queued, planning


def release(graph, queued, planning, job_id, error):
    with graph.transaction() as tx:
        head, _ = lifecycle(tx, queued.id)
        if head.id != planning.id:
            return
        bounded = IdeaGraph(tx)
        IdeaQueue(bounded, mission_row=lambda identity: None).record_failed_conversations(
            queued.id, planning_job_id=job_id, error=error, actor=str(graph.scope.principal))
        requeued = tx.put_node('Idea', {**dict(queued.payload), 'status': 'queued'},
            {'creator': str(graph.scope.principal), 'planning_job': job_id,
             'recovered_planning_claim': planning.id})
        tx.put_edge(requeued.id, planning.id, 'supersedes')


def revise(graph, idea_id, *, expected_digest, payload, actor, operation, provenance):
    from .ideas import component
    with graph.transaction() as tx:
        head = eligible(tx, idea_id, expected_digest=expected_digest)
        nodes, _ = component(tx, idea_id)
        bounded = IdeaGraph(tx)
        if idea_claims.current_idea_conversations(bounded, set(nodes)):
            raise ServiceError('work.read_only', 'planning')
        roots = [node for node in nodes.values() if not bounded.neighbors(node.id, edge_type='supersedes')]
        if len(roots) != 1:
            raise ServiceError('idea.lifecycle_conflict', idea_id)
        if str(payload.get('repository_root') or '') != str(head.payload.get('repository_root') or ''):
            raise ServiceError('work.repository_immutable')
        successor = tx.put_node('Idea', dict(payload), {**dict(provenance or {}),
            'creator': str(graph.scope.principal), 'work_operation': operation})
        tx.put_edge(successor.id, head.id, 'supersedes')
        return roots[0], successor
