"""Native portfolio equivalence without request-time graph exports."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.portfolio import portfolio_report
from agentos.storage.database import Database, Scope
from agentos.storage.identity import IdentityAdmin
from agentos.storage.portfolio_report import resource
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.report_snapshot import export_snapshot
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand, ObservedEvent
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with native_fixture(binaries) as (dsn, admin), TemporaryDirectory(prefix='aos-portfolio-query-') as directory:
        scope, reader, project, private = scoped_identity(admin, 'portfolio queries')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            graph = ProjectGraph(database, scope, project)
            hidden = ProjectGraph(database, scope, private)
            workflow = WorkflowStore(database)
            for owner, identity in ((graph, 'public-mission'), (hidden, 'private-mission')):
                workflow.create(scope, owner.project, mission_id=identity, goal='Portfolio fixture', key=identity)
                run = owner.put_node('Run', {}, {'creator': 'fixture'})
                owner.put_edge(identity, run.id, 'executed_as')
                usage = owner.put_node('Event', {'kind': 'run.usage', 'cost_usd': 2.5}, {'creator': 'fixture'})
                owner.put_edge(run.id, usage.id, 'produced')
                owner.put_node('Receipt', {'effect': 'merge', 'run': run.id}, {'creator': 'fixture'})
            # An in-flight mission puts a timestamped row in the active section.
            for version, (state, trigger) in enumerate((('APPROVED', 'approve'), ('RUNNING', 'launch'))):
                request = WorkflowCommand if version == 0 else ObservedEvent
                workflow.apply(scope, graph.project, request(mission_id='public-mission', to_state=state, trigger=trigger,
                    expected_version=version, run_id=None), key=f'public-mission:{version}')
            with graph.transaction() as tx:
                for index in range(200):
                    tx.put_node('Event', {'kind': 'irrelevant', 'i': index}, {'creator': 'fixture'})
            now = datetime.now(timezone.utc)
            cases = [(graph, False, 1), (graph, True, 2),
                     (ProjectGraph(database, Scope(scope.workspace, reader), project), True, 1)]
            before = graph.mutation_token()
            for index, (source, workspace, count) in enumerate(cases):
                path = Path(directory) / f'expected-{index}.sqlite3'
                export_snapshot(None, path, graph=source, workspace=workspace)
                expected = portfolio_report(path, now=now)
                with patch('agentos.storage.portfolio_report.datetime') as clock, patch(
                        'agentos.storage.report_snapshot.export_snapshot', side_effect=AssertionError('request exported history')):
                    clock.now.return_value = now
                    result = resource(source, workspace=workspace)
                actual = result['value']
                json.dumps(result)  # the HTTP route serializes this verbatim
                assert actual['active']['items'] and all(isinstance(item['updated_at'], str) for item in actual['active']['items'])
                for key in ('schema', 'observed_at', 'window', 'projects', 'active', 'attention', 'delivery', 'cost'):
                    assert actual[key] == expected[key], (key, actual[key], expected[key])
                assert actual['coverage']['missions'] == count and actual['source']['lag'] == 0
            assert graph.mutation_token() == before
            IdentityAdmin(admin).remove_membership(scope.workspace, project, reader)
            try:
                resource(cases[-1][0])
            except Exception:
                pass
            else:
                raise AssertionError('revoked reader received report')
            return {'native_matches_exported_report': True, 'request_never_exports_graph': True,
                    'project_workspace_reader_scope': True, 'no_writes': True, 'production_connected': False}
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
