"""Existing Brain delegation behavior on disposable PostgreSQL; no agents run."""

from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.jobs import JobStore
from agentos.storage.project_graph import ProjectGraph
from tests import test_brain_delegation as cases
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def scope_checks(database, admin, blobs):
    import psycopg
    from concurrent.futures import ThreadPoolExecutor
    from agentos import brain_delegation
    from agentos.graph import GraphError
    from agentos.storage.brain_planning import plan_result, conversation_mission
    from agentos.storage.database import Scope
    from agentos.storage.identity import IdentityAdmin
    from agentos.storage.node_reads import select
    from tools.postgres_core_proof import rejected
    from tools.postgres_runtime_checks import transaction_checks

    scope, reader, project, private = scoped_identity(admin, 'Brain outcome isolation')
    graph = ProjectGraph(database, scope, project, blobs=blobs)
    hidden = ProjectGraph(database, scope, private, blobs=blobs)
    reading = ProjectGraph(database, Scope(scope.workspace, reader), project, blobs=blobs)
    transaction_checks(graph)
    fixture = cases.ExactScopeGrantTest()
    fixture.graph = graph
    goal, idea = fixture._goal(), fixture._idea()
    def grant(_):
        return brain_delegation.create_decision(graph, goal=goal, idea_ids=[idea.id],
            repo_root='/repo', repository_identity=fixture.IDENTITY, brain_epoch=2, actor=fixture.ACTOR)
    with ThreadPoolExecutor(max_workers=4) as pool:
        grants = list(pool.map(grant, range(4)))
    assert sum(created for _, created in grants) == 1
    assert len({node.id for node, _ in grants}) == 1
    rejected(psycopg.errors.InsufficientPrivilege, lambda: brain_delegation.create_decision(
        reading, goal=goal, idea_ids=[idea.id], repo_root='/repo', repository_identity=fixture.IDENTITY,
        brain_epoch=2, actor=fixture.ACTOR))
    with graph.transaction() as tx:
        for index in range(1001):
            tx.put_node('Decision', {'kind': 'unrelated', 'index': index}, {'creator': 'fixture'})
    assert [node.id for node in brain_delegation._grant_decisions(graph)] == [grants[0][0].id]
    assert not list(brain_delegation._grant_decisions(hidden))
    assert not select(graph, 'Decision', payload={'kind': brain_delegation.KIND}, before=grants[0][0].id)
    jobs = JobStore(database, blobs)
    mission = graph.put_node('Mission', {'goal': 'fixture'}, {'creator': 'fixture'})
    jobs.accept(scope, project, job_id='pending', kind='plan_queued_idea', request={'idea_id': idea.id})
    result = {'job_id': 'pending'}
    assert plan_result(graph, result, idea_id=idea.id) is None
    claim = jobs.claim(scope, project, 'pending', expected_version=0)
    assert plan_result(graph, result, idea_id=idea.id) is None
    jobs.finish(scope, project, 'pending', claim['token'], result={'mission_id': mission.id})
    assert plan_result(reading, result, idea_id=idea.id) == mission.id
    assert plan_result(graph, result, idea_id='wrong') is None
    assert plan_result(hidden, result, idea_id=idea.id) is None
    jobs.accept(scope, project, job_id='other-kind', kind='new_idea', request={})
    claim = jobs.claim(scope, project, 'other-kind', expected_version=0)
    jobs.finish(scope, project, 'other-kind', claim['token'], result={'mission_id': mission.id})
    assert plan_result(graph, {'job_id': 'other-kind'}) is None
    conversations = [graph.put_node('Conversation', {'turns': []}, {'creator': 'fixture'}) for _ in range(2)]
    graph.put_edge(conversations[1].id, conversations[0].id, 'supersedes')
    graph.put_edge(conversations[1].id, mission.id, 'proposes')
    jobs.accept(scope, project, job_id='questions', kind='plan_queued_idea', request={'idea_id': idea.id})
    claim = jobs.claim(scope, project, 'questions', expected_version=0)
    jobs.finish(scope, project, 'questions', claim['token'], result={'conversation_id': conversations[0].id})
    with graph.transaction():
        assert plan_result(graph, {'job_id': 'questions'}, idea_id=idea.id) == mission.id
        assert conversation_mission(graph, conversations[1].id) == mission.id
    assert conversation_mission(hidden, conversations[0].id) is None
    assert conversation_mission(graph, mission.id) is None
    assert conversation_mission(graph, None) is None
    rejected(GraphError, lambda: graph.neighbors('missing'))
    secret = hidden.put_node('Idea', {'text': 'private'}, {'creator': 'fixture'})
    rejected(GraphError, lambda: graph.neighbors(secret.id, direction='both'))
    IdentityAdmin(admin).revoke(scope.workspace, reader)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: plan_result(reading, result))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.neighbors(idea.id))


def settle(graph, job_id, mission_id, *, status='done', idea_id=None):
    jobs = JobStore(graph.database, graph.blobs)
    jobs.accept(graph.scope, graph.project, job_id=job_id, kind='plan_queued_idea',
                request={'idea_id': idea_id} if idea_id else {})
    if status == 'queued':
        return
    claim = jobs.claim(graph.scope, graph.project, job_id, expected_version=0)
    if status == 'done':
        jobs.finish(graph.scope, graph.project, job_id, claim['token'], result={'mission_id': mission_id})
    elif status == 'error':
        jobs.finish(graph.scope, graph.project, job_id, claim['token'], error_code='fixture.failed')


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix='aos-delegation-') as directory, native_fixture(binaries) as (dsn, admin):
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        blobs = BlobStore(Path(directory) / 'blobs')
        # Two cases mutate SQLite tables; native lifecycle/scope equivalents run below.
        legacy_only = {'test_plan_action_mission_id_resolves_a_settled_job_only',
                       'test_settled_job_resolution_pins_kind_and_idea'}
        suite = unittest.TestSuite()
        for cls in (cases.ExactScopeGrantTest, cases.AuditDelegatedEffectTest, cases.DerivedIdeaGrantTest):
            for name in cls.__dict__:
                if name.startswith('test_') and name not in legacy_only:
                    suite.addTest(cls(name))
        try:
            # The cases build their own native graph through NativeGraphCase.
            with patch.object(cases, 'settle_planning_job', settle):
                result = unittest.TextTestRunner(verbosity=2).run(suite)
            assert result.wasSuccessful(), 'native Brain delegation cases failed'
            scope_checks(database, admin, blobs)
            return dict(schema='agentos.delegation-proof.v1', native_behavior_cases=result.testsRun,
                        concurrent_grant_deduplication=True, completed_job_and_conversation_outcomes=True,
                        nested_read_write_rollback=True, project_and_revocation_denials=True,
                        providers_invoked=False, production_connected=False)
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
