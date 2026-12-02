"""Native deploy attribution is scoped, bounded, atomic, and repeatable."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.deploy import Deployer, DeployConfig
from agentos.storage.database import Database, Scope
from agentos.storage.graph import GraphStore
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix='aos-deploy-receipts-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, foreign = scoped_identity(admin, 'deploy receipt fixture')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        graph = ProjectGraph(database, scope, project)
        other = ProjectGraph(database, scope, foreign)
        commits = ['1' * 40, '2' * 40, '3' * 40]
        candidate, previous = 'f' * 40, '0' * 40
        health = {'commit': candidate, 'fixture': True}
        bindings = []
        for target, sha in ((graph, commits[0]), (graph, commits[1]), (other, commits[2]), (graph, '9' * 40)):
            mission = target.put_node('Mission', {'goal': 'fixture'}, {'creator': 'fixture'})
            run = target.put_node('Run', {}, {'creator': 'fixture', 'mission': mission.id})
            target.put_node('Receipt', {'effect': 'merge', 'sha': sha, 'run': run.id}, {'creator': 'fixture'})
            bindings.append((mission.id, run.id, sha))
        deployer = Deployer(DeployConfig(root, Path(sys.executable), root / 'state'))
        deployer._deployed_range_commits = lambda *_args: commits

        def deploy():
            return deployer.record_deploy_receipts(previous, candidate, health)

        def deployed():
            with database.transaction(scope) as conn:
                return conn.execute("SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
                    "AND type='Receipt' AND convert_from(payload,'UTF8')::jsonb->>'effect'='deploy'",
                    (scope.workspace, project)).fetchall()

        try:
            try:
                graph.nodes_of_type('Receipt', limit=2_147_483_647)
                raise AssertionError('native page bound did not reject')
            except ValueError as exc:
                assert str(exc) == 'storage.invalid_page_size'
            with patch('agentos.storage.runtime.open_graph', return_value=graph), \
                    patch.object(graph, 'nodes_of_type', side_effect=AssertionError('broad receipt scan')):
                with patch.object(GraphStore, 'put_edge', side_effect=RuntimeError('fixture edge failure')):
                    failed = deploy()
                assert not failed['recorded'] and len(failed['skipped']) == 3 and not deployed()
                with ThreadPoolExecutor(max_workers=2) as workers:
                    results = list(workers.map(lambda _: deploy(), range(2)))
                records = [record for result in results for record in result['recorded']]
                assert len(records) == 2 and len(deployed()) == 2, results
                expected = {(mission, run, sha) for mission, run, sha in bindings[:2]}
                assert {(r['mission'], r['run'], r['commit']) for r in records} == expected
                for result in results:
                    assert result['skipped'] == [{'commit': commits[2], 'reason': 'no_delivery_record'}]
                for record in records:
                    receipt = graph.require(record['receipt'])
                    assert receipt.payload['health'] == health
                    assert receipt.payload['deployed_commit'] == candidate == receipt.payload['candidate_sha']
                    assert receipt.payload['merge_commit'] == record['commit']
                    assert receipt.provenance['mission'] == record['mission']
                    assert [node.id for _, node in graph.neighbors(receipt.id, edge_type='receipt_of')] == [record['mission']]
                assert not deploy()['recorded'] and len(deployed()) == 2
            reading = ProjectGraph(database, Scope(scope.workspace, reader), project)
            with patch('agentos.storage.runtime.open_graph', return_value=reading):
                denied = deploy()
                assert not denied['recorded'] and len(denied['skipped']) == 3 and len(deployed()) == 2
        finally:
            database.close()
        return {'native_page_bound_preserved': True, 'exact_range_and_project_attribution': True,
            'receipt_and_edge_atomic': True, 'concurrent_replay_idempotent': True,
            'read_only_membership_denied': True, 'production_connected': False}


if __name__ == '__main__':
    proof_cli(prove, __doc__)
