"""Prove deployment reads native work and never falls back to a stale SQLite copy."""

import json
import os
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.deploy import (DRAIN_UNREADABLE, Deployer, DeployConfig, DeployError,
                            await_verifying_reviewing_drain)
from agentos.deploy_expectations import expectations
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.jobs import JobStore
from agentos.storage.schema import VERSION
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import open_graph, selected_config
from agentos.storage.deploy_state import busy, delivering, require_native_release
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def prove_delivering(root):
    """An unresolved access intent holds a release until resolved or stale."""
    graph = open_graph(root)
    try:
        assert delivering(root, time.time(), 600) == []
        intent = {'effect': 'access_intent', 'run': 'run-1', 'grant_id': 'grant-1',
                  'access_status': 'intent', 'code': 'access.intent_recorded'}
        graph.put_node('Receipt', intent, {'creator': 'agentos-access-broker'})
        graph.put_node('Receipt', {**intent, 'run': 'run-2', 'grant_id': 'grant-2'},
                       {'creator': 'agentos-access-broker'})
        now = time.time()
        assert delivering(root, now, 600) == ['grant-1', 'grant-2']
        assert delivering(root, now + 700, 600) == [], 'a stale intent never holds'
        graph.put_node('Receipt', {**intent, 'effect': 'pull_request', 'access_status': 'success'},
                       {'creator': 'agentos-access-broker'})
        graph.put_node('Receipt', {**intent, 'run': 'run-2', 'grant_id': 'grant-2',
                                   'effect': 'access_result', 'access_status': 'unresolved'},
                       {'creator': 'agentos-access-broker'})
        assert delivering(root, now, 600) == []
    finally:
        graph.close()


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix='aos-native-deploy-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory).resolve()
        scope, _, project, other = scoped_identity(admin, 'native deploy')
        host = IdentityAdmin(admin).host(scope.workspace, 'fixture')
        selected = root / 'runtime.json'
        runtime = root / 'runtime.dsn'
        runtime.write_text(make_conninfo(dsn, user='aos_runtime'))
        runtime.chmod(0o600)
        selected.write_text(json.dumps(dict(version=1, workspace=str(scope.workspace), principal=str(scope.principal),
            project=str(project), host=str(host), dsn_file=str(runtime), blobs_dir=str(root / 'bodies'))))
        selected.chmod(0o600)
        (root / 'graph.sqlite3').write_text('stale source must not be opened')
        deployer = Deployer(DeployConfig(repo=Path(__file__).resolve().parents[1], python=Path(sys.executable), state_root=root))
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            jobs = JobStore(database, BlobStore(root / 'bodies'))
            with patch.dict(os.environ, {'AGENTOS_POSTGRES_CONFIG': str(selected)}):
                assert expectations(root)['graph_schema_version'] == VERSION
                assert 'AGENTOS_POSTGRES_CONFIG' not in deployer.gate_environment()
                missing = SimpleNamespace(git=lambda *args, **kwargs: SimpleNamespace(returncode=1))
                rejected(DeployError, lambda: require_native_release(missing, 'a' * 40))
                present = SimpleNamespace(git=lambda *args, **kwargs: SimpleNamespace(returncode=0))
                require_native_release(present, 'b' * 40)
                assert deployer.active_planning_jobs() == 0
                assert busy(root) == [], 'an idle core releases at once'
                assert await_verifying_reviewing_drain(root, timeout_seconds=0)['drained']
                jobs.accept(scope, other, job_id='queued-native-job', kind='fixture', request={})
                assert deployer.active_planning_jobs() == 1
                # A queued job is durable and starts after a restart (cfab8276);
                # only a running one holds the core release.
                assert busy(root) == [], 'a queued job does not hold the core release'
                assert deployer.planning_job_detail()[0]['job_id'] == 'queued-native-job'
                claim = jobs.claim(scope, other, 'queued-native-job', expected_version=0)
                assert deployer.planning_job_detail()[0]['status'] == 'running'
                assert busy(root) == ['queued-native-job'], 'a running job holds the core release'
                jobs.finish(scope, other, 'queued-native-job', claim['token'], result={'done': True})
                assert deployer.active_planning_jobs() == 0
                assert busy(root) == []
                prove_delivering(root)
                admin.execute('DELETE FROM agentos.memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s',
                    (scope.workspace, other, scope.principal))
                rejected(DeployError, deployer.active_planning_jobs)
                assert not await_verifying_reviewing_drain(root, timeout_seconds=0)['drained']
                assert delivering(root, time.time(), 600) == [DRAIN_UNREADABLE]
                assert busy(root) == [DRAIN_UNREADABLE], 'unreadable state reads as busy'
                runtime.write_text('host=/definitely-not-a-postgres-socket dbname=missing connect_timeout=1')
                rejected(DeployError, deployer.active_planning_jobs)
                assert (root / 'graph.sqlite3').read_text() == 'stale source must not be opened'
            runtime.write_text(make_conninfo(dsn, user='aos_runtime'))
            with patch.dict(os.environ):
                os.environ.pop('AGENTOS_POSTGRES_CONFIG', None)
                # A state root that holds only a SQLite graph is refused, not opened.
                assert selected_config(root) is None
                rejected(StorageError, lambda: open_graph(root))
                (root / 'postgres.json').write_text(selected.read_text())
                (root / 'postgres.json').chmod(0o600)
                assert selected_config(root) == str(root / 'postgres.json')
                native = open_graph(root)
                assert isinstance(native, ProjectGraph)
                native.close()
            assert (root / 'graph.sqlite3').read_text() == 'stale source must not be opened'
        finally:
            database.close()
        return dict(native_selected_attempts=True, all_project_drain=True, no_sqlite_fallback=True,
                    failed_authority_defers=True, native_schema_expected=True, gate_environment_isolated=True,
                    delivery_intents_hold_until_resolved=True)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
