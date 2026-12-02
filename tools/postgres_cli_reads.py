"""Current CLI reads against native fixtures, including stale-file rejection."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
from unittest.mock import patch


def exercise(root, scope, project, database):
    from agentos import cli, engine_score, policy
    from agentos.failure_index import graph_event_rows
    from agentos.phase_analytics import graph_run_labels
    from agentos.report_graph import open_report_connection
    from agentos.storage.project_graph import ProjectGraph
    from agentos.storage.workflow import WorkflowStore
    from tools import fastlane, hygiene_audit, verify_kimi_live

    graph = ProjectGraph(database, scope, project)
    WorkflowStore(database).create(scope, project, mission_id='current-mission',
                                   goal='Current native mission', key='current-mission')
    graph.put_node('Event', {'kind': 'workflow.transition', 'mission': 'current-mission',
                            'state': 'DRAFT', 'trigger': 'created'}, {'creator': 'fixture'})
    # A stale or broken legacy file must never become the live source.
    stale = root / 'graph.sqlite3'
    stale.write_bytes(b'retired database must not be opened')
    before = graph.mutation_token()
    with patch.dict(os.environ, {'AGENTOS_STATE_ROOT': str(root),
                                'AGENTOS_POSTGRES_CONFIG': str(root / 'postgres.json')}):
        for arguments in (['scoreboard'], ['impact', 'current-mission'],
                          ['evidence', 'current-mission'], ['replay', 'current-mission']):
            output = io.StringIO()
            with redirect_stdout(output):
                status = cli.main(arguments)
            assert status == 0, (arguments, output.getvalue())
            json.loads(output.getvalue())
        with patch.object(fastlane, 'STATE', root):
            assert fastlane.latest_state('current-mission') == ('DRAFT', 'created', '')
            assert fastlane.latest_state('missing') == (None, '', '')
            output = io.StringIO()
            with redirect_stdout(output):
                assert fastlane.lineage('current-mission') == 0
                assert fastlane.groom() == 0
            assert 'DRAFT\tcreated' in output.getvalue()
        with patch.object(hygiene_audit, 'STATE_ROOT', root):
            assert hygiene_audit.parked_findings() == []
        assert graph_event_rows(stale)[0]['mission_id'] == 'current-mission'
        assert graph_run_labels(stale) == {}
        assert verify_kimi_live.inspect('current-mission')['failures'] == ['mission has no Kimi Run']
        with redirect_stdout(io.StringIO()):
            assert engine_score.main() == 0
        with open_report_connection(stale) as connection:
            assert connection.execute('SELECT count(*) FROM nodes').fetchone()[0] >= 2
        assert graph.mutation_token() == before
        _projection_commands(root)
        _principal_commands(root)
        assert graph.mutation_token() == before
        store = policy.PolicyStore(root / 'policy.json')
        key = 'routing.reroute_decision_after_seconds'
        assert store.set_value(key, 1200, 'fixture') == 1200
        assert graph.events_with_kind_prefix(kind_prefix='policy.changed')
        assert not list(root.glob('.policy-stage-*'))
        with patch.object(store, '_persist_values', side_effect=OSError('fixture disk failure')):
            assert store.set_value(key, 1300, 'fixture') == 1300
        assert json.loads((root / 'policy.json').read_text())['values'][key] == 1300
        saved = (root / 'policy.json').read_bytes()
        from agentos.storage.graph import GraphStore
        with patch.object(GraphStore, 'put_node', side_effect=RuntimeError('fixture transaction rollback')):
            try:
                store.set_value(key, 1400, 'fixture')
            except policy.PolicyError:
                pass
            else:
                raise AssertionError('failed graph commit accepted')
        assert (root / 'policy.json').read_bytes() == saved
        assert not list(root.glob(policy.STAGE_PREFIX + '*' + policy.STAGE_SUFFIX))
        _canary_commands(root, graph)
    assert stale.read_bytes() == b'retired database must not be opened'
    stale.unlink()
    with patch.dict(os.environ, {'AGENTOS_STATE_ROOT': str(root),
                                'AGENTOS_POSTGRES_CONFIG': str(root / 'postgres.json')}):
        for arguments in (['failures', 'rebuild'], ['failures', 'odds'], ['phase-dwell', 'rebuild']):
            with redirect_stdout(io.StringIO()):
                assert cli.main(arguments) == 0, arguments
    assert not (root / 'operational.db').exists()
    return {'current_native_reports': True, 'native_policy_write': True,
            'native_canary_recorded_without_provider': True,
            'native_projection_drill_repair_and_stale_refusal': True,
            'stale_sqlite_ignored': True, 'reports_do_not_mutate_graph': True}


def _projection_commands(root):
    from agentos import cli
    def invoke(mode, expected, credentials='admin-dsn'):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(['rebuild-projections', mode, '--admin-dsn-file',
                             str(root / credentials)])
        result = json.loads(output.getvalue())
        assert code == expected, result
        return result
    assert invoke('--repair', 2)['error'] == 'projection_rebuild.fresh_green_drill_required'
    assert invoke('--drill', 2, 'runtime-dsn')['error'] == 'projection_rebuild.native_administration_required'
    assert invoke('--drill', 0)['equal']
    assert invoke('--repair', 0)['repaired']


def _principal_commands(root):
    """Native principal administration needs the explicit admin DSN and nothing less."""
    from agentos.principals import PrincipalError
    from agentos.storage.cli_principals import open_principals
    from agentos.storage.database import StorageError
    for credentials, code in ((None, 'native_administration_required'),
                              (root / 'runtime-dsn', 'storage.bearer_administration_required')):
        try:
            with open_principals(root, credentials):
                raise AssertionError(f'principals opened with {credentials}')
        except PrincipalError as exc:
            assert exc.code == code, (credentials, exc.code)
    with open_principals(root, root / 'admin-dsn') as store:
        assert isinstance(store.list(), list)
        # Native create needs an explicitly enrolled identity; a bare subject is refused.
        try:
            store.create('cli-fixture-principal')
        except StorageError as exc:
            assert str(exc) == 'storage.bearer_explicit_identity_required', exc
        else:
            raise AssertionError('native principal created without an enrolled identity')


def _canary_commands(root, graph):
    from agentos import cli
    from agentos.brain_canary import BRAIN_EPOCH
    ideas = [graph.put_node('Idea', {'text': f'Native canary {index}', 'status': 'queued',
                                   'repository_root': str(root)}, {'creator': 'fixture'})
             for index in range(5)]
    goal = graph.put_node('Memory', {'kind': 'constraint',
        'statement': 'Run only this canary: ' + ' '.join(node.id for node in ideas),
        'scope': {'repo_root': str(root)},
        'tags': ['operator-brain', 'standing-intent', f'brain-epoch-{BRAIN_EPOCH}']},
        {'creator': 'operator-brain'})
    output = io.StringIO()
    with redirect_stdout(output):
        status = cli.main(['canary-start', *[node.id for node in ideas],
                           '--repo-root', str(root), '--goal-id', goal.id])
    assert status == 0, output.getvalue()
    assert graph.get(json.loads(output.getvalue())['start_id']).type == 'Evidence'
    # History changed since the successful projection drill. Repair must refuse.
    with redirect_stdout(io.StringIO()) as output:
        assert cli.main(['rebuild-projections', '--repair', '--admin-dsn-file',
                         str(root / 'admin-dsn')]) == 2
    assert json.loads(output.getvalue())['error'] == 'projection_rebuild.graph_changed_since_drill'
