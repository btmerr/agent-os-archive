"""Three scoped resident Drivers, one host canary cycle and one heartbeat."""

from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos import server
from agentos.engine_health import record_canary_event, cached_canary_table, cached_quota_table, record_quota_event
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.worker_projects import selected, validate, pipeline_rows
from agentos.storage.workflow import WorkflowStore
from agentos.worker import run_worker, read_heartbeat, write_heartbeat
from agentos.workflow import WorkflowCommand, ObservedEvent
from tests.support import wait_until
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, proof_cli


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix='aos-project-workers-') as directory, native_fixture(binaries) as (dsn, admin):
        scope, reader, first, second = scoped_identity(admin, 'resident project workers')
        identity = IdentityAdmin(admin)
        third, excluded = [identity.project(scope.workspace, label) for label in ('third', 'excluded')]
        for project in (third, excluded):
            identity.membership(scope.workspace, project, scope.principal, 'owner')
        projects = [first, second, third]
        host = identity.host(scope.workspace, 'fixture host')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            workflows = WorkflowStore(database)
            for project in [*projects, excluded]:
                for state in ('APPROVED', 'RUNNING', 'VERIFYING'):
                    name = f'{project}-{state}'
                    workflows.create(scope, project, mission_id=name, goal=name, key=name)
                    workflows.apply(scope, project, WorkflowCommand(name, 'APPROVED', 'approve', expected_version=0), key=name+'-approve')
                    if state != 'APPROVED':
                        workflows.apply(scope, project, ObservedEvent(name, 'RUNNING', 'launch', expected_version=1), key=name+'-run')
                    if state == 'VERIFYING':
                        workflows.apply(scope, project, ObservedEvent(name, 'VERIFYING', 'verify_begin', expected_version=2), key=name+'-verify')
            with mission_services(database, scope, reader, first, host, Path(directory)) as (service, readonly):
                service._native_reconcile.__self__.blobs = BlobStore(Path(directory) / 'blobs')
                service.graph.runtime_config = {'worker_projects': list(map(str, projects))}
                for invalid in ([first, first], [second], ['invalid']):
                    service.graph.runtime_config['worker_projects'] = list(map(str, invalid))
                    rejected(StorageError, lambda: selected(service))
                service.graph.runtime_config['worker_projects'] = list(map(str, projects))
                rejected(psycopg.errors.InsufficientPrivilege, lambda: validate(readonly, [first]))
                with admin.transaction():
                    admin.execute('SELECT position FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE', (scope.workspace,))
                    validate(service, projects)  # Permission-only heartbeat must not wait on the writer.
                with patch.object(service, 'list_missions', side_effect=AssertionError('heartbeat hydrated mission detail')):
                    assert [row['mission_id'] for row in pipeline_rows(service)] == [f'{first}-VERIFYING']
                calls, errors, canaries, seen_services = [], [], [], {}
                stop = threading.Event()
                prior = write_heartbeat(service.state_root, canaries_ready=False, worker_started_at=123)
                def observe(bound, operation, mission_id=None):
                    project = bound.graph.project
                    assert project in projects
                    assert bound.previous_worker_heartbeat == prior
                    with bound.graph.transaction() as tx:
                        tx.put_node('Event', {'kind': 'fixture.worker', 'operation': operation}, {'creator': 'fixture'})
                    calls.append((project, operation, mission_id))
                    seen_services[project] = bound
                    return []
                def startup(bound):
                    canaries.append(bound.graph.project)
                    at = time.time()
                    record_canary_event(bound.graph, {'engine': 'codex', 'passed': True, 'observed_at': at})
                    quota = cached_quota_table(bound.graph)['codex']
                    quota.pop('signal', None)
                    record_quota_event(ProjectGraph(database, scope, third),
                        {**quota, 'observed_at': at + 1, 'state': 'exhausted',
                            'source': 'execution.terminal', 'family': 'quota_exhausted', 'cooldown_until': at + 3600})
                    bound.startup_canaries_ready = True
                def run():
                    try:
                        run_worker(service, stop_event=stop, parent_watch=False, heartbeat_interval=0.03)
                    except BaseException as exc:
                        errors.append(exc)
                thread = threading.Thread(target=run)
                driver = server.Driver
                with ExitStack() as patches:
                    patches.enter_context(patch.object(MissionService, 'run_startup_canaries', startup))
                    patches.enter_context(patch.object(MissionService, 'maybe_schedule_canary_refresh', return_value=[]))
                    patches.enter_context(patch.object(MissionService, '_mission_summary_row', lambda self, row, **kw: row))
                    for name in ('reconcile', 'dispatch_queued', 'recover_restart_failures', 'observe_orphaned_pipelines', 'retire_stale_recovery_decisions'):
                        patches.enter_context(patch.object(MissionService, name, lambda self, op=name: observe(self, op)))
                    patches.enter_context(patch.object(MissionService, 'poll', lambda self, mission_id: observe(self, 'poll', mission_id)))
                    patches.enter_context(patch.object(server, 'Driver', side_effect=lambda bound: driver(bound, interval=0.03)))
                    patches.enter_context(patch('traceback.print_exc'))
                    thread.start()
                    try:
                        wait_until(lambda: errors or (len({p for p, op, _ in calls if op == 'poll'}) == 3 and
                            len((read_heartbeat(service.state_root) or {}).get('verifying_reviewing', [])) == 3), timeout=20)
                        assert not errors, errors
                        heartbeat = read_heartbeat(service.state_root)
                        assert heartbeat['canaries_ready'] and heartbeat['projects'] == list(map(str, projects))
                        assert set(heartbeat['verifying_reviewing']) == {f'{p}-VERIFYING' for p in projects}
                        assert set(heartbeat['follow_through']['projects']) == set(map(str, projects))
                        assert canaries == [first]
                        for project, bound in seen_services.items():
                            assert cached_canary_table(bound.graph)['codex']['passed']
                            assert (project, 'poll', f'{project}-RUNNING') in calls
                            assert bound._admission_lock is service._admission_lock
                        assert cached_quota_table(seen_services[third].graph)['codex']['state'] == 'exhausted'
                        untouched = ProjectGraph(database, scope, excluded)
                        assert untouched.events_matching(kind='fixture.worker', limit=1) == []
                        identity.membership(scope.workspace, third, scope.principal, 'reader')
                        thread.join(timeout=10)
                        assert not thread.is_alive() and errors
                        # The demotion stops the worker. If it lands inside an open
                        # snapshot, PostgreSQL reports the membership conflict first.
                        assert isinstance(errors[0], psycopg.errors.InsufficientPrivilege) or (
                            isinstance(errors[0], psycopg.errors.SerializationFailure)
                            and 'agentos.memberships' in str(errors[0])), errors
                        assert not read_heartbeat(service.state_root)['canaries_ready']
                    finally:
                        stop.set()
                        thread.join(timeout=15)
                        assert not thread.is_alive()
        finally:
            database.close()
    return dict(three_project_drivers=True, scoped_running_and_queue_reads=True,
        excluded_project_untouched=True, one_host_canary_cycle=True, aggregate_heartbeat=True,
        previous_incarnation_retained=True, revocation_stops_group=True,
        providers_invoked=False, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
