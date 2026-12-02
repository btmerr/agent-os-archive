"""Disposable native watchdog and factory-report adoption proof."""

from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.report_graph import current_graph_snapshot
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.maintenance import planning_snapshot_facts, protected_runs, check_live_probes
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.portfolio_report import resource
from agentos.storage.report_snapshot import export_snapshot
from agentos.storage.workflow import WorkflowStore
from tools.graphmart import build_mart
from tools.infra_watchdog import _unsettled_run_ids, observe_finished_planning_snapshots, SETTLED_MISSION_STATES
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli, mission_services


def supersession_cases(database, scope, reader, project, host, root):
    import psycopg
    from agentos.workflow import WorkflowCommand
    from agentos.storage.maintenance import supersession_missions
    with mission_services(database, scope, reader, project, host, root) as (service, reading), ExitStack() as stack:
        for target in (service, reading):
            for method in ('_run_event_anchor_housekeeping', '_run_deslop_emitter',
                           '_run_orphaned_planning_claim_sweep', '_run_queue_auto_groom',
                           '_run_ceremony_auto_answers'):
                stack.enter_context(patch.object(target, method))
            target.remote_factory = Mock(side_effect=AssertionError('provider forbidden'))
        graph = service.graph
        workflow = WorkflowStore(database)
        workflow.create(scope, project, mission_id='closed', goal='fixture', key='closed')
        workflow.apply(scope, project, WorkflowCommand(mission_id='closed', to_state='CANCELLED',
            trigger='cancel', expected_version=0), key='cancel-closed')
        decision = graph.put_node('Decision', {'kind': 'fixture'}, {'creator': 'fixture'})
        graph.put_edge(decision.id, 'closed', 'decides')
        rejected(psycopg.errors.InsufficientPrivilege, reading.reconcile_supersession_cleanup)
        assert not graph.neighbors(decision.id, edge_type='answers', direction='in')
        assert service.reconcile_supersession_cleanup() == []
        assert service.reconcile_supersession_cleanup() == []
        answers = graph.neighbors(decision.id, edge_type='answers', direction='in')
        assert len(answers) == 1 and answers[0][1].payload['choice'] == 'withdrawn'
        assert workflow.get(scope, project, 'closed')['state'] == 'CANCELLED'
        # Startup proofs end before the five-minute housekeeping cadence.
        # Exercise one real due Driver tick so later hooks cannot hide behind it.
        from agentos.server import Driver
        driver, errors = Driver(service, interval=0), []
        driver._next_fast_cleanup_at = 0
        with patch.object(service, 'maybe_schedule_canary_refresh'), patch.object(
                driver._stop_event, 'wait', side_effect=lambda _: driver.stop()), patch(
                'traceback.print_exc', side_effect=lambda: errors.append(sys.exception())):
            driver.run()
        assert not errors, [repr(error) for error in errors]
        graph.put_node('Receipt', {'effect': 'superseded_pull_request_close',
            'predecessor_pr': 'old-pr', 'successor_mission': 'replacement'}, {'creator': 'fixture'})
        with patch.object(service, '_maybe_mission_row', return_value={'run_id': 'old-run'}), patch.object(
                service, '_mission_pr', return_value=(SimpleNamespace(id='old-pr'), None, root)):
            assert service._close_superseded_pr(SimpleNamespace(id='replacement'), {}, SimpleNamespace(id='old')) is None
        service.remote_factory.assert_not_called()
        with graph.transaction() as tx:
            expected = {tx.put_node('Mission', {'goal': f'pagination fixture {index}'},
                        {'creator': 'fixture'}).id for index in range(1001)}
        actual = [node.id for node in supersession_missions(graph)]
        assert expected <= set(actual) and len(actual) == len(set(actual))


def planning_snapshot_cases(database, scope, project, root, configure, reader):
    """Merged, active, asking and unbound planning snapshots read in one snapshot."""
    from agentos.storage.blobs import BlobStore
    from agentos.storage.conversations import ConversationStore
    from agentos.storage.jobs import JobStore
    from agentos.workflow import WorkflowCommand, ObservedEvent, trigger_kind, COMMAND
    graph = ProjectGraph(database, scope, project)
    workflow, jobs = WorkflowStore(database), JobStore(database, BlobStore(root / 'blobs'))

    def conversation(payload=None):
        first = graph.put_node('Conversation', {'turn': 0}, {'creator': 'fixture'})
        head = graph.put_node('Conversation', {'turn': 1, **(payload or {})}, {'creator': 'fixture'})
        graph.put_edge(head.id, first.id, 'supersedes')
        return first, head

    def bound(label):
        first, head = conversation()
        workflow.create(scope, project, mission_id=f'snapshot-{label}', goal='fixture',
                        key=f'snapshot-{label}', conversation_id=head.id)
        ConversationStore(database).bind(scope, project, head.id, f'snapshot-{label}',
                                         expected_version=-1, key=f'snapshot-{label}')
        return first, head

    def job(label, request, *, finished):
        job_id = f'snapshot-{label}-job'
        jobs.accept(scope, project, job_id=job_id, kind='reply', request=request)
        claim = jobs.claim(scope, project, job_id, expected_version=0)
        if finished:
            jobs.finish(scope, project, job_id, claim['token'], result={})
        return job_id

    first, merged_head = bound('merged')
    run = graph.put_node('Run', {}, {'creator': 'fixture'})
    graph.put_edge('snapshot-merged', run.id, 'executed_as')
    for version, (state, trigger) in enumerate((('APPROVED', 'approve'), ('RUNNING', 'launch'),
            ('VERIFYING', 'verify_begin'), ('REVIEWING', 'review_begin'),
            ('DRAFT_READY', 'delivered'), ('MERGED', 'merge_finalized'))):
        event = WorkflowCommand if trigger_kind(trigger) == COMMAND else ObservedEvent
        workflow.apply(scope, project, event('snapshot-merged', state, trigger, expected_version=version,
                                             run_id=run.id), key=f'snapshot-merged-{trigger}')
    merged = job('merged', {'conversation_id': merged_head.id}, finished=True)
    active_first, active_head = bound('active')
    active = job('active', {'conversation_id': active_head.id}, finished=True)
    # The running job sits on an earlier revision of the same conversation.
    job('active-earlier', {'conversation_id': active_first.id}, finished=False)
    decision = graph.put_node('Decision', {'kind': 'fixture'}, {'creator': 'fixture'})
    graph.put_edge(decision.id, 'snapshot-active', 'decides')
    asking_first, asking_head = conversation({'planning_interview': {'question_batch': '1. Which?'}})
    asking = job('asking', {'conversation_id': asking_head.id}, finished=True)
    unbound = job('unbound', {'idea_id': 'fixture-idea'}, finished=True)
    names = [merged, active, asking, unbound, 'snapshot-missing']
    facts = planning_snapshot_facts(root, names)
    assert facts == {
        merged: {'conversation_root': first.id, 'mission_id': 'snapshot-merged', 'mission_state': 'MERGED',
                 'active_job': False, 'open_decision': False},
        active: {'conversation_root': active_first.id, 'mission_id': 'snapshot-active',
                 'mission_state': 'SPEC_READY', 'active_job': True, 'open_decision': True},
        asking: {'conversation_root': asking_first.id, 'mission_id': None,
                 'mission_state': None, 'active_job': False, 'open_decision': True},
        unbound: {'conversation_root': None, 'mission_id': None, 'mission_state': None,
                  'active_job': False, 'open_decision': False},
        'snapshot-missing': {'conversation_root': None, 'mission_id': None, 'mission_state': None,
                             'active_job': False, 'open_decision': False}}, facts
    folders = root / 'planning-snapshots'
    for name in (*names, '.locks'):
        (folders / name).mkdir(parents=True)
    assert observe_finished_planning_snapshots(str(root)) == [str(folders / merged)]
    configure(reader)
    assert planning_snapshot_facts(root, names) is None, 'incomplete scope coverage'
    configure(scope.principal)
    with patch.dict(os.environ):
        os.environ.pop('AGENTOS_POSTGRES_CONFIG', None)
        assert planning_snapshot_facts(root / 'blobs', names) is None, 'not a native store'
    return names


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix='aos-maintenance-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, 'maintenance')
        host = IdentityAdmin(admin).host(scope.workspace, 'fixture')
        runtime_dsn = make_conninfo(dsn, user='aos_runtime')
        credentials = root / 'dsn'
        credentials.write_text(runtime_dsn)
        credentials.chmod(0o600)
        config = dict(version=1, workspace=str(scope.workspace), principal=str(scope.principal),
                      project=str(project), host=str(host), dsn_file=str(credentials),
                      blobs_dir=str(root / 'blobs'), worker_projects=[str(project), str(private)])
        marker = root / 'postgres.json'
        def configure(principal):
            marker.write_text(json.dumps(dict(config, principal=str(principal))))
            marker.chmod(0o600)
        configure(scope.principal)
        database = Database(runtime_dsn)
        try:
            graph = ProjectGraph(database, scope, project)
            hidden = ProjectGraph(database, scope, private)
            store = WorkflowStore(database)
            store.create(scope, project, mission_id='active', goal='fixture', key='active')
            store.create(scope, private, mission_id='other', goal='fixture', key='other')
            run = graph.put_node('Run', {'allocation': {'run_id': 'retained-run'}}, {'creator': 'fixture'})
            graph.put_edge('active', run.id, 'executed_as')
            hidden.put_node('Event', {'kind': 'fixture.hidden'}, {'creator': 'fixture'})
            before = graph.mutation_token()
            # No SQLite live file exists. Selection must still use PostgreSQL.
            with patch.dict(os.environ, {'AGENTOS_POSTGRES_CONFIG': str(marker)}):
                with current_graph_snapshot(root) as snapshot:
                    assert snapshot.stat().st_mode & 0o777 == 0o600
                    with closing(sqlite3.connect(snapshot)) as conn:
                        metadata = json.loads(conn.execute("SELECT value FROM meta WHERE key='report_source'").fetchone()[0])
                        assert metadata['backend'] == 'postgresql' and len(metadata['projects']) == 2
                        assert conn.execute('SELECT count(*) FROM missions').fetchone()[0] == 2
                        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='agent_principals'").fetchone()[0] == 0
                    assert protected_runs(root, SETTLED_MISSION_STATES) == {'retained-run'}
                    # Cleanup must see new references even while an earlier report exists.
                    late = graph.put_node('Run', {'allocation': {'run_id': 'later-run'}}, {'creator': 'fixture'})
                    graph.put_edge('active', late.id, 'executed_as')
                    assert _unsettled_run_ids(root / 'graph.sqlite3') == {'retained-run', 'later-run'}
                assert not snapshot.exists()
                assert graph.mutation_token() != before
                before = graph.mutation_token()
                result = build_mart(root, root / 'mart.sqlite3')
                assert result['counts']['missions'] == 2
                assert graph.mutation_token() == before
                assert build_mart(root, root / 'mart.sqlite3')['refresh_mode'] == 'incremental'
                usage = graph.put_node('Event', {'kind': 'run.usage', 'cost_usd': 2.5}, {'creator': 'fixture'})
                graph.put_edge(run.id, usage.id, 'produced')
                assert build_mart(root, root / 'mart.sqlite3')['refresh_mode'] == 'incremental'
                build_mart(root, root / 'fresh.sqlite3')
                from agentos.graphmart_incremental import TABLE_KEYS
                with closing(sqlite3.connect(root / 'mart.sqlite3')) as incremental, closing(sqlite3.connect(root / 'fresh.sqlite3')) as full:
                    for table in (*TABLE_KEYS, 'edges'):
                        assert sorted(incremental.execute(f'SELECT * FROM {table}')) == sorted(full.execute(f'SELECT * FROM {table}')), table
                preserved = (root / 'mart.sqlite3').read_bytes()
                with patch('tools.graphmart._load_source', side_effect=RuntimeError('fixture interrupted refresh')):
                    rejected(RuntimeError, lambda: build_mart(root, root / 'mart.sqlite3'))
                assert (root / 'mart.sqlite3').read_bytes() == preserved
                portfolio = resource(graph, workspace=True)
                assert portfolio['available'] and portfolio['value']['coverage']['missions'] == 2
                assert portfolio['value']['source']['lag'] == 0
                assert resource(graph)['value']['coverage']['missions'] == 1
                from agentos.storage.database import Scope
                reading = ProjectGraph(database, Scope(scope.workspace, reader), project)
                assert resource(reading, workspace=True)['value']['coverage']['missions'] == 1
                with patch('agentos.storage.maintenance.default_channels', return_value=[]):
                    assert check_live_probes(root, str(root))['checked'] == 0
                configure(reader)
                rejected(StorageError, lambda: export_snapshot(root, root / 'denied.sqlite3'))
                assert not (root / 'denied.sqlite3').exists()
                assert _unsettled_run_ids(root / 'graph.sqlite3') is None
                configure(scope.principal)
                supersession_cases(database, scope, reader, project, host, root)
                snapshot_names = planning_snapshot_cases(database, scope, project, root, configure, reader)
                occupied = root / 'occupied'
                occupied.write_text('preserve')
                rejected(FileExistsError, lambda: export_snapshot(root, occupied))
                assert occupied.read_text() == 'preserve'
                credentials.write_text('host=/missing-maintenance-fixture connect_timeout=1 dbname=missing')
                assert _unsettled_run_ids(root / 'graph.sqlite3') is None
                assert planning_snapshot_facts(root, snapshot_names) is None
            return {'native_report_and_factory': True, 'two_project_coverage': True,
                    'fresh_cleanup_protection': True, 'incomplete_scope_and_unavailable_refused': True,
                    'read_only_report': True, 'temporary_files_removed': True,
                    'incremental_equals_full_with_late_evidence': True, 'failed_refresh_preserves_report': True,
                    'native_reconciliation_and_receipt_deduplication': True,
                    'finished_planning_snapshots_read': True,
                    'production_connected': False, 'providers_called': False}
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
