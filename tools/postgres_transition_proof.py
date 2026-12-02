"""Native Brain claims and concurrent planning reads on disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos import brain_recovery, brain_canary, scout, skillscan, product_gate, live_proof, deslop
from agentos.service import MissionService, ServiceError
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.jobs import JobStore
from agentos.storage.planning_attempt import PlanningAttempt
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_launch import close_bound_service
from tests.factories import ScriptedOracleTransport
from tests.test_planning_interview import proposal
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli
from tools.postgres_service_jobs_proof import seed


def claims(service, repository):
    parsed = proposal()
    parsed['mission']['writable_paths'] = ['app.py']
    parsed['mission']['verification_commands'] = [['python3', '-m', 'unittest', 'tests.test_admin']]
    service.transports['stub'] = ScriptedOracleTransport([parsed])
    view = service.new_idea(idea_text='Offline help', repo_root=str(repository), engine='stub')
    identity = view['mission_id']
    version = service.operator_mission_version(identity)
    args = dict(mission_id=identity, mission_version=version, world_digest='fixture-world',
                action='approve', actor='operator-brain')
    stale = service.claim_operator_brain_action(**{**args, 'mission_version': 'old'})
    assert stale['status'] == 'stale' and not stale['effect']
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: service.claim_operator_brain_action(**args), range(2)))
    assert sorted(row['status'] for row in results) == ['claimed', 'duplicate'], results
    duplicate = service.claim_operator_brain_action(**{**args, 'action': 'cancel_mission'})
    assert duplicate['status'] == 'duplicate' and not duplicate['effect']
    approved = service.approve(mission_id=identity, digest=view['mission_digest'],
        base_commit=view['mission']['repository']['base_commit'])
    assert approved['state'] == 'APPROVED', approved
    return identity


def reads(graph, hidden, mission):
    creator = {'creator': 'operator-brain'}
    decision = graph.put_node('Decision', {'kind': 'operator_brain.authorization',
        'recovery_mission_id': mission, 'recovery_disposition': 'retry_pipeline'}, creator)
    action = {'kind': 'operator_brain.action', 'authorization_id': decision.id, 'status': 'success'}
    graph.put_node('Event', action, creator)
    graph.put_node('Event', action, creator)  # One authorization counts once.
    delegated = {'kind': 'operator_brain.action', 'authorization_mode': 'goal_delegated',
        'goal_delegation': {'action_class': 'retry', 'mission_id': mission, 'action': 'retry_pipeline'},
        'status': 'failure'}
    graph.put_node('Event', delegated, creator)
    graph.put_node('Event', delegated, {'creator': 'untrusted'})
    graph.put_node('Event', {**delegated, 'status': 'awaiting_human'}, creator)
    hidden.put_node('Event', delegated, creator)
    assert brain_recovery.attempts_consumed(graph, mission, 'retry_pipeline') == 2
    assert brain_recovery.attempts_consumed(graph, mission, 'retry_run') == 0
    assert brain_canary.derived_ideas(graph, 'missing-goal') == []
    report = graph.put_node('Evidence', {'schema': scout.Scout.REPORT_SCHEMA, 'mission_id': mission}, creator)
    hidden.put_node('Evidence', report.payload, creator)
    assert scout.latest_recorded_report(graph, mission).id == report.id
    memory = graph.put_node('Memory', {'tags': [skillscan.TAG, skillscan.SIGNATURE_TAG_PREFIX + 'fixture']}, creator)
    assert skillscan.recorded_signatures(graph) == {'fixture'}
    replacement = graph.put_node('Memory', {'tags': []}, creator)
    graph.put_edge(replacement.id, memory.id, 'supersedes')
    assert not skillscan.recorded_signatures(graph)
    assert isinstance(product_gate.project_gate_outcomes(graph), dict)
    from agentos.mission_queries import MissionQueries
    page = MissionQueries(graph).graph_window(types=['Evidence'], limit=2)
    assert [n['id'] for n in page['nodes']] == [report.id], page
    assert MissionQueries(graph).graph_window(types=[], limit=2)['nodes'] == []
    assert graph.verify(mission)
    skillscan.record_candidate(graph, {'signature': 'native-record', 'missions': [mission]}, actor='fixture', choice='adopted')
    assert 'native-record' in skillscan.recorded_signatures(graph)
    assert deslop._deslop_idea_heads(graph) == [] and deslop._last_emit_marker(graph) is None


def visuals(service, repository, mission):
    from agentos.work_product import WorkProduct
    from agentos.visual_history import VisualHistory
    from agentos.visual_capture import _record_capture_receipt
    work = WorkProduct(service).create(text='Native visual history', repo_root=str(repository), actor='fixture')
    history = VisualHistory(service)
    version = history.capture(work['work_id'], title='Native saved view', preview={})
    assert history.list(work['work_id'])['versions'][0]['id'] == version['id']
    marked = history.mark_known_good(work['work_id'], version['id'])
    assert history._known_good_marker(work['work_id']).payload['version_id'] == version['id']
    assert marked == history.mark_known_good(work['work_id'], version['id'])
    node = service.graph.require(version['id'])
    def claim():
        return history._claim_restore_request(work['work_id'], node, 'fixture-token', {}, 'fixture')
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: claim(), range(2)))
    assert sum(request is not None for _, request in results) == 1
    receipt_args = dict(effect='visual_capture_failed', capture_key='fixture-key', work_id=work['work_id'],
        mission_id='', run_id='', head_commit='a' * 40, error='fixture')
    assert _record_capture_receipt(service, **receipt_args).id == _record_capture_receipt(service, **receipt_args).id
    run = service.graph.put_node('Run', {'mission_id': mission}, {'creator': 'fixture'})
    service.graph.put_edge(mission, run.id, 'executed_as')
    event = service.graph.put_node('Event', {'kind': 'audit-stream'}, {'creator': 'fixture'})
    service.graph.put_edge(run.id, event.id, 'produced')
    events, more = service.graph.mission_events(kind='audit-stream', limit=1)
    assert [(node.id, mid) for node, mid in events] == [(event.id, mission)] and not more
    assert service.graph.mission_events(after=event.id, kind='audit-stream') == ([], False)
    assert service.activity(limit=1)[0]['node_id'] == event.id
    identity = dict(key='sha256:' + 'a' * 64, mission_id=mission, run_id=run.id,
                    target_id='desktop', head_commit='a' * 40)
    first = history.capture_automatic(work['work_id'], capture_identity=identity, preview={})
    second = history.capture_automatic(work['work_id'], capture_identity=identity, preview={})
    assert first['id'] == second['id'] and second['idempotent']


def snapshot_fencing(graph, blobs):
    jobs = JobStore(graph.database, blobs)
    scope, project = graph.scope, graph.project
    jobs.accept(scope, project, job_id='snapshot-fixture', kind='fixture', request={})
    claim = jobs.claim(scope, project, 'snapshot-fixture', expected_version=0)
    bound = PlanningAttempt(graph.database, blobs, scope, project, 'snapshot-fixture', claim['token']).graph()
    with ThreadPoolExecutor(max_workers=1) as pool:
        from agentos.storage.integrity import verify as verify_graph
        def verify(conn, workspace, **kwargs):
            # A full integrity scan must not block other workers' journal writes.
            pool.submit(graph.put_node, 'Event', {'kind': 'concurrent-writer'}, {'creator': 'fixture'}).result(timeout=3)
            return verify_graph(conn, workspace, **kwargs)
        with patch('agentos.storage.integrity.verify', side_effect=verify):
            assert bound.verify_integrity()['healthy']
        def illegal_write():
            with bound.database.read_snapshot(scope):
                assert bound.get('absent') is None
                bound.put_node('Event', {'kind': 'read-write-attempt'}, {'creator': 'fixture'})
        rejected(StorageError, illegal_write)
        def lost_during_read(conn, workspace, **kwargs):
            pool.submit(jobs.finish, scope, project, 'snapshot-fixture', claim['token'], result={}).result(timeout=3)
            return verify_graph(conn, workspace, **kwargs)
        with patch('agentos.storage.integrity.verify', side_effect=lost_during_read), patch.object(
                graph.database.integrity_observations, 'publish') as publish:
            rejected(StorageError, bound.verify_integrity)
            publish.assert_not_called()
    rejected(StorageError, lambda: bound.put_node('Event', {'kind': 'late-worker'}, {'creator': 'fixture'}))
    assert not graph.events_matching(kind='late-worker')


def warnings(service):
    from agentos.attention import Notifier
    from agentos.storage.notification_pending import pending
    from agentos.storage.node_reads import select
    from tools.postgres_notification_proof import draft
    graph = service.graph
    mission, _ = draft(service, 'audit-warning')
    notifier = Notifier(graph, channels=[Mock(channel_id='audit-fixture', background_delivery=False)])
    try:
        # A fresh draft cannot emit a 24-hour reminder even if its caller errs.
        from agentos.storage.notification_warnings import notify
        notify(notifier, mission, dict(state='DRAFT_READY', transition='aging-24h',
            event_class='draft_aging', title='fixture', body='fixture'))
        assert not select(graph, 'Receipt', payload={'effect': 'state_notification', 'channel': 'audit-fixture'})
        service._observe(mission.id, 'MERGED', trigger='merge_finalized', cursor=service._cursor(mission.id))
        def record(signal):
            return graph.put_node('Event', {'kind': 'live.probe', 'mission_id': mission.id,
                'criterion': 'fixture', 'signal': signal}, {'creator': live_proof.ACTOR})
        record('passed')
        record('failed')
        for _ in range(2):
            live_proof._notify_regression(graph, notifier, mission, 'fixture', 'a' * 40, {'http_status': 500})
        assert len(select(graph, 'Receipt', payload={'effect': 'state_notification', 'channel': 'audit-fixture'})) == 1
        with graph.transaction() as tx:
            assert len(pending(tx, 'audit-fixture')) == 1
        record('passed')
        with graph.transaction() as tx:
            assert pending(tx, 'audit-fixture') == []
        record('failed')
        live_proof._notify_regression(graph, notifier, mission, 'fixture', 'a' * 40, {'http_status': 500})
        assert len(select(graph, 'Receipt', payload={'effect': 'state_notification', 'channel': 'audit-fixture'})) == 2
    finally:
        notifier.close()


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix='aos-transition-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        repository = seed(root)
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        scope, _, project, private = scoped_identity(admin, 'transition audit')
        blobs = BlobStore(root / 'bodies')
        graph = ProjectGraph(database, scope, project, blobs=blobs)
        hidden = ProjectGraph(database, scope, private, blobs=blobs)
        catalog = IdentityAdmin(admin)
        host = catalog.host(scope.workspace, 'fixture')
        catalog.bind_checkout(scope.workspace, host, str(repository.resolve()), project)
        rejected(ServiceError, lambda: MissionService(graph, state_root=root / 'invalid-state',
            oracle_transports={}, engines={}))
        service = MissionService(graph, state_root=root / 'state', engines={'stub': object()},
            oracle_transports={}, persistence=PostgresServicePersistence(graph, host=host,
                notification_channels=[], blobs=blobs))
        try:
            identity = claims(service, repository)
            from agentos import policy
            from agentos.server import cockpit_fleet_projection
            original = policy.get_string
            with patch.object(policy, 'get_string', side_effect=lambda key:
                    'stub=3' if key == 'engine.slots' else original(key)):
                fleet = cockpit_fleet_projection(service)
            assert next(row['capacity'] for row in fleet['engines'] if row['engine'] == 'stub') == 3
            reads(graph, hidden, identity)
            visuals(service, repository, identity)
            assert deslop._active_mission_writable_paths(service) == ['app.py']
            assert service.scoreboard()['totals']['missions'] >= 1
            from agentos.oracle.planner import Planner
            Planner(graph, {})._wait_for_deployment_convergence('a' * 40)
            assert service.replay(identity)['mission_id'] == identity
            warnings(service)
            snapshot_fencing(graph, blobs)
        finally:
            close_bound_service(service)
            database.close()
    return dict(native_brain_claim_and_approval=True, recovery_counts=True, scoped_reports=True,
        concurrent_integrity_writer=True, read_only_enforced=True, expired_worker_denied=True,
        providers_invoked=False, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
