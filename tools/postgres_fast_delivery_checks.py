"""Fast delivery needs a pinned approval and exact broker publication evidence."""

from datetime import datetime, timedelta, timezone

from agentos.access_broker import AccessBroker, AccessGrant, CREATE_GITHUB_DRAFT
from agentos.ids import content_digest
from agentos.mission import mission_digest
from agentos.graph import GraphError
from agentos.storage.fast_delivery import authorized
from agentos.storage.delivery_recovery_cards import reviewed
from agentos.storage.database import StorageError
from tools.postgres_core_proof import rejected


def publish(graph, mission, run, record, repository, answer):
    target = {'repository': record.repository, 'base_branch': 'main', 'base_commit': repository['base_commit'],
              'head_branch': record.head_branch, 'head_commit': record.head_commit, 'is_draft': True}
    grant = AccessGrant.derive(workspace=repository['root'], repository=record.repository, mission_id=mission.id,
        run_id=run.id, principal='agentos', operation=CREATE_GITHUB_DRAFT, target=target,
        reviewed_candidate_digest=content_digest({'head_commit': record.head_commit}),
        destination={'provider': 'github', 'repository': record.repository, 'base_branch': 'main', 'head_branch': record.head_branch},
        expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(), use_limit=1, approving_answer_id=answer.id)
    assert AccessBroker(graph)._success(grant, {**target, 'number': record.number, 'url': record.url}).ok


def checks(service, other, draft, root):
    graph = service.graph
    repository = {'root': str(root.resolve()), 'slug': 'fixture/repo', 'base_commit': 'a' * 40}
    for mode in ('fast', 'guarded', 'revoked', 'wrong-head'):
        label = 'fast-authority-' + mode
        run, pr, record, _ = draft(label, repository=repository)
        mission = graph.require(label)
        digest = mission_digest(dict(mission.payload))
        decision = graph.put_node('Decision', {'options': ['approve'], 'mission_digest': digest}, {'creator': 'fixture'})
        graph.put_edge(decision.id, label, 'decides')
        answer = graph.put_node('Answer', {'choice': 'approve', 'workflow_mode': 'guarded' if mode == 'guarded' else 'fast',
            'digest': digest, 'base_commit': repository['base_commit']}, {'creator': 'fixture-owner'})
        graph.put_edge(answer.id, decision.id, 'answers')
        with graph.transaction() as tx:
            assert not authorized(tx, run, record.head_commit)
        publish(graph, mission, run, record, repository, answer)
        if mode == 'revoked':
            graph.put_node('Receipt', {'effect': 'access_grant_revocation', 'approving_answer_id': answer.id}, {'creator': 'fixture-owner'})
        head = 'c' * 40 if mode == 'wrong-head' else record.head_commit
        with graph.transaction() as tx:
            assert authorized(tx, run, head) is (mode == 'fast')
            if mode == 'fast':
                reviewed(tx, run, head)
            else:
                rejected(StorageError, lambda: reviewed(tx, run, head))
        with other.transaction() as tx:
            rejected((StorageError, GraphError), lambda: authorized(tx, run, head))
