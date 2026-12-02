#!/usr/bin/env python3
"""Native mission pages and canonical count projections on disposable data."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage.database import Database
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.identity import IdentityAdmin
from agentos.storage.workflow import WorkflowStore
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, proof_cli
from tools.postgres_page_checks import exercise_pages


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix='aos-mission-query-') as directory, native_fixture(binaries) as (dsn, admin):
        scope, reader, project, private = scoped_identity(admin, 'mission queries')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        host = IdentityAdmin(admin).host(scope.workspace, 'fixture')
        try:
            with mission_services(database, scope, reader, project, host, Path(directory)) as (service, reading):
                graph = service.graph
                exercise_pages(service, reading, ProjectGraph(database, scope, private))
                store = WorkflowStore(database)
                store.create(scope, project, mission_id='missing-node', goal='fixture', key='missing-node')
                before = graph.mission_count()
                with admin.transaction():
                    # A graph-less imported/corrupted mission must retain the
                    # old inner-join exclusion, including after node restore.
                    row = admin.execute("SELECT * FROM agentos.graph_nodes WHERE workspace_id=%s AND id='missing-node'",
                                        (scope.workspace,)).fetchone()
                    admin.execute("DELETE FROM agentos.graph_nodes WHERE workspace_id=%s AND id='missing-node'", (scope.workspace,))
                    assert graph.mission_count() == before  # deletion uncommitted
                assert graph.mission_count() == before - 1
                assert graph.mission_rows(mission_id='missing-node') == []
                from agentos.storage.graph import NODE_COLUMNS
                columns = NODE_COLUMNS.split(',')
                admin.execute(f"INSERT INTO agentos.graph_nodes({NODE_COLUMNS}) VALUES({','.join(['%s'] * len(columns))})",
                              row[:len(columns)])
                assert graph.mission_count() == before
                admin.execute("UPDATE agentos.missions SET graph_present=false WHERE workspace_id=%s AND id='missing-node'", (scope.workspace,))
                assert graph.mission_count() == before
                assert graph.verify_integrity()['healthy']
                with patch.object(database.integrity_observations, 'schedule'), patch.object(
                        graph, 'verify_integrity', side_effect=AssertionError('summary audit')):
                    page = service.mission_summary_page(limit=2)
                    assert page['integrity']['available'] and 'verified_token' in page['integrity']
                    assert len(page['missions']) == 2
                assert service.mission_execution_page(limit=1)['snapshot_token']
            return dict(summary_uses_observation_only=True, scoped_keyset_and_execution_binding=True,
                        missing_canonical_nodes_remain_excluded=True, derived_presence_cannot_be_forged=True,
                        original_hashes_preserved=True, production_connected=False, providers_invoked=False)
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
