"""Exercise native doctor and usage against disposable scoped PostgreSQL fixtures."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos import cli, doctor
from agentos.backup import MirrorResolution, create_backup, record_drill
from agentos.graph import Graph, GraphError
from agentos.runner.process import ProcessHandle, RunPaths
from agentos.storage.database import Database, Scope
from agentos.storage.identity import IdentityAdmin
from agentos.storage.process_registry import PostgresProcessRegistry, fence
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.push_registry import PushRegistry
from agentos.storage.report_snapshot import export_snapshot
from agentos.storage.service_observations import increment
from agentos.usage import lifetime_usage, burn_report
from tools.postgres_backup_proof import private
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo
    from agentos.storage.blobs import BlobStore

    with TemporaryDirectory(prefix='aos-doctor-proof-') as temporary, native_fixture(binaries) as (dsn, admin):
        root = Path(temporary).resolve()
        scope, reader, project, private_project = scoped_identity(admin, 'native diagnostics')
        host = IdentityAdmin(admin).host(scope.workspace, 'fixture host')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        graph = ProjectGraph(database, scope, project)
        graph.state_root = root / 'state'
        graph.state_root.mkdir(mode=0o700)
        graph.blobs = BlobStore(root / 'blobs')
        graph.runtime_config = {'version': 1, 'workspace': scope.workspace, 'principal': scope.principal,
            'project': project, 'host': host, 'blobs_dir': str(graph.blobs.root), 'postgres_bin': str(binaries),
            'backup_dsn_file': str(private(root / 'backup.dsn', dsn)),
            'dsn_file': str(private(root / 'runtime.dsn', make_conninfo(dsn, user='aos_runtime')))}
        mirror = MirrorResolution(None, 'disabled')
        try:
            conversations = [graph.put_node('Conversation', {'engine': 'fixture',
                'turns': [{'role': 'oracle', 'tokens': n}]}, {'creator': 'fixture'}) for n in range(60)]
            revision = graph.put_node('Conversation', {'engine': 'fixture',
                'turns': [{'role': 'oracle', 'tokens': 900}]}, {'creator': 'fixture'})
            graph.put_edge(revision.id, conversations[-1].id, 'supersedes')
            run = graph.put_node('Run', {'engine': 'fixture', 'supervisor_pid': 12345,
                'run_dir': str(root / 'run')}, {'creator': 'fixture'})
            observations = [graph.put_node('Event', {'kind': 'run.usage', 'engine': 'fixture',
                'tokens': value, 'cost_usd': value / 100}, {'creator': 'fixture'}) for value in (12, 20)]
            graph.put_edge(run.id, observations[0].id, 'produced')
            graph.put_edge(observations[1].id, observations[0].id, 'supersedes')
            nodes = [(run, observations)]
            # The same rows, read through the SQLite graph reader, establish the exact existing usage semantics.
            export_snapshot(None, root / 'expected.sqlite3', graph=graph)
            legacy = Graph.open_readonly(root / 'expected.sqlite3')
            try:
                expected = lifetime_usage(legacy)
                expected_burn = burn_report(legacy)
            finally:
                legacy.close()
            # A native aggregate must not perform an N+1 graph walk or materialize a million rows.
            with patch.object(graph, 'neighbors', side_effect=AssertionError('per-node traversal')), \
                    patch.object(graph, 'nodes_of_type', side_effect=AssertionError('unbounded materialization')):
                actual = lifetime_usage(graph)
                assert burn_report(graph) == expected_burn
            for key in ('record_count', 'observed_tokens', 'observed_cost_usd', 'unknown_token_records', 'unknown_cost_records', 'complete'):
                assert actual[key] == expected[key], (key, actual, expected)
            assert len(actual['sources']) == 50 and actual['source_details_truncated_count'] == 11
            private_graph = ProjectGraph(database, scope, private_project)
            private_event = private_graph.put_node('Event', {'kind': 'run.usage', 'engine': 'private', 'tokens': 99999}, {'creator': 'fixture'})
            from agentos.storage.graph import GraphStore
            with database.transaction(scope) as conn:
                GraphStore(conn, scope, project).put_edge(private_event.id, nodes[0][1][1].id, 'supersedes')
            assert lifetime_usage(graph) == actual
            registry = PostgresProcessRegistry(database, scope, project, host=host)
            registry.record(ProcessHandle(nodes[0][0].id, 12345, RunPaths(root / 'run')))
            with graph.transaction() as tx:
                increment(tx, 'dispatch_failures')
            PushRegistry(graph).register(dict(device_id='fixture-device-01', bundle_id='example.fixture',
                environment='sandbox', token='ab' * 32))
            # No SQLite fallback, implicit connection, PID probe, provider, or subprocess is needed.
            with patch.object(doctor.sqlite3, 'connect', side_effect=AssertionError('SQLite fallback')), \
                    patch.object(doctor, 'refresh_stale_async', side_effect=AssertionError('provider refresh')):
                shallow = doctor.shallow_diagnose(graph, engine_capabilities={})
                deep = doctor.diagnose(graph, engine_capabilities={}, mirror=mirror)
                assert shallow['graph_db']['backend'] == 'postgresql' and shallow['graph_db']['exists']
                assert shallow['push_delivery']['registered_device_count'] == 1
                assert deep['node_counts']['Conversation'] == 61 and deep['dispatch_failures'] == 1
                assert deep['processes'][0]['pid_alive'] is None
                assert deep['orphans']['status'] == 'unknown' and not deep['complete']
                assert deep['lifetime_usage'] == actual and 'private' not in deep['usage']['engines']
                assert deep['state_root'] == str(graph.state_root)
                output = StringIO()
                service = SimpleNamespace(graph=graph, engine_capabilities=lambda: {}, engine_slots={})
                # The CLI resolves its own mirror; a disposable one keeps it off iCloud Drive,
                # whose undownloaded placeholder files block a read on a Mac.
                mirror_root = root / 'mirror'
                mirror_root.mkdir(mode=0o700)
                with patch.object(cli, 'build_service', return_value=service), redirect_stdout(output), \
                        patch.dict('os.environ', {'AGENTOS_BACKUP_MIRROR': str(mirror_root)}):
                    assert cli.main(['doctor']) == 0
                assert json.loads(output.getvalue())['graph_db']['backend'] == 'postgresql'
            with graph.transaction() as tx:
                fence(tx.conn, scope, project, reason='disposable restore')
            fenced = doctor.diagnose(graph, engine_capabilities={}, mirror=mirror)
            assert fenced['processes'][0]['status'] == 'reconciliation_required'
            assert not fenced['processes'][0]['process_authority']
            backup = create_backup(graph, graph.state_root, mirror=mirror)
            # A prior SQLite drill cannot qualify PostgreSQL recovery.
            import time
            record_drill(graph.state_root, {'verified_at': time.time(), 'ok': True})
            healthy = doctor.diagnose(graph, engine_capabilities={}, mirror=mirror)['backups']
            assert healthy['newest_set']['roles_archived'] and not healthy['restore_drill_fresh']
            (backup / 'roles.sql').write_text('corrupted fixture')
            damaged = doctor.diagnose(graph, engine_capabilities={}, mirror=mirror)['backups']
            assert not damaged['newest_set']['complete'] and damaged['warnings']
            restricted = ProjectGraph(database, Scope(scope.workspace, reader), project)
            restricted.state_root = graph.state_root
            restricted_report = doctor.diagnose(restricted, engine_capabilities={}, mirror=mirror)
            assert restricted_report['chain']['healthy'] is False
            assert restricted_report['node_counts'] == deep['node_counts']
            assert restricted_report['push_delivery']['registered_device_count'] == 0
            IdentityAdmin(admin).revoke(scope.workspace, reader)
            rejected(psycopg.errors.InsufficientPrivilege, lambda: doctor.diagnose(restricted, deep=False, engine_capabilities={}))
            # Preserve the exact existing cycle rejection, including bounded recursion.
            graph.put_edge(nodes[0][1][0].id, nodes[0][1][1].id, 'supersedes')
            rejected(GraphError, lambda: lifetime_usage(graph))
        finally:
            database.close()
    return dict(schema='agentos.native-doctor-proof.v1', shallow_and_deep=True, cli=True,
        scoped_usage_matches_sqlite=True, bounded_sources_and_no_per_node_queries=True,
        revoked_membership_denied=True, private_project_filtered=True, no_pid_authority=True,
        corrupt_backup_detected=True, sqlite_drill_not_accepted=True, no_live_effects=True)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
