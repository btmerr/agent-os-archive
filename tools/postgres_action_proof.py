"""Disposable capability consumption through native recovery choices; no providers."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from unittest.mock import Mock
from types import SimpleNamespace
from io import BytesIO
import hashlib
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos import attention
from agentos.service import MissionService
from agentos.storage import action_history, action_consume, recovery
from agentos.storage.action_capabilities import ActionCapabilities
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_core_proof import rejected
from tools.postgres_pipeline_restart_proof import create
from tools.postgres_pipeline_choices_proof import offer
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture, proof_cli


def card(graph, kind='pipeline_recovery', choices=None):
    return graph.put_node('Decision', dict(kind=kind, options=choices or ['defer', 'resume']), {'creator': 'fixture'})


def mint(graph, decision, choice='defer', now=100.):
    return attention.mint_notification_action_capability(graph, '/unused-native-action.sqlite3', decision=decision,
        choice=choice, channel='fixture', actor='forged owner label', now=now)


def tap(service, nonce, **kwargs):
    return attention.consume_notification_action(service.graph, '/unused-native-action.sqlite3', service,
        nonce=nonce, now=kwargs.pop('now', 101.), **kwargs)


def checks(admin, service, reading, private):
    import psycopg
    graph = service.graph
    issued = []
    safe = card(graph)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: mint(reading.graph, safe))
    catalog = IdentityAdmin(admin)
    catalog.membership(graph.scope.workspace, graph.project, reading.graph.scope.principal, 'writer')
    rejected(StorageError, lambda: mint(reading.graph, safe))
    with reading.graph.database.transaction(reading.graph.scope) as conn:
        assert conn.execute('SELECT count(*) AS n FROM notification_actions').fetchone()['n'] == 0
    assert mint(graph, card(graph, 'delivery_recovery'), 'resume') is None
    assert mint(graph, card(graph, 'mission', ['approve']), 'approve') is None
    before = graph.mutation_token()
    with patch.object(GraphStore, 'put_edge', side_effect=RuntimeError('fixture issuance rollback')):
        rejected(RuntimeError, lambda: mint(graph, safe))
    assert graph.mutation_token() == before
    with patch.object(action_consume, 'invoke', side_effect=AssertionError('refused capability invoked')):
        assert tap(service, 'unknown')['outcome'] == 'unknown'
        wrong = mint(graph, safe)
        issued.append(wrong)
        assert tap(service, wrong, choice='resume')['outcome'] == 'wrong_choice'
        assert tap(service, wrong)['outcome'] == 'wrong_choice'
        expired = mint(graph, safe)
        issued.append(expired)
        assert tap(service, expired, now=1001.)['outcome'] == 'expired'
        assert tap(service, expired)['outcome'] == 'expired'
    row = create(service, 'native-action-defer')
    decision, _ = offer(service, row)
    nonce = mint(graph, decision)
    issued.append(nonce)
    def race(_):
        return tap(service, nonce)['outcome']
    with ThreadPoolExecutor(max_workers=4) as workers:
        outcomes = list(workers.map(race, range(4)))
    assert outcomes.count('consumed') == 1, outcomes
    answers = graph.neighbors(decision.id, edge_type='answers', direction='in')
    assert len(answers) == 1 and answers[0][1].payload['approver'] == str(graph.scope.principal)
    assert tap(service, nonce)['outcome'] == 'replayed'
    from agentos.server import _post_act_capability
    request = SimpleNamespace(headers={}, rfile=BytesIO(), _send_json=Mock())
    with patch('agentos.server._wake_brain'):
        _post_act_capability(request, service, None, Mock(group=lambda index: nonce))
    assert request._send_json.call_args.kwargs['status'] == 200
    assert request._send_json.call_args.args[0]['outcome'] == 'replayed'
    assert mint(graph, decision) is None
    # A callback can commit an Answer, then lose its response. Never run it again.
    row = create(service, 'native-action-response-loss')
    decision, _ = offer(service, row)
    lost = mint(graph, decision)
    issued.append(lost)
    original = action_consume.invoke
    def response_lost(*args):
        original(*args)
        raise RuntimeError('fixture response loss')
    with patch.object(action_consume, 'invoke', side_effect=response_lost):
        assert tap(service, lost)['outcome'] == 'ambiguous'
    with patch.object(action_consume, 'invoke', side_effect=AssertionError('ambiguous request replayed')):
        assert tap(service, lost)['outcome'] == 'ambiguous'
        _post_act_capability(request, service, None, Mock(group=lambda index: lost))
    assert request._send_json.call_args.kwargs['status'] == 409
    assert len(graph.neighbors(decision.id, edge_type='answers', direction='in')) == 1
    pending = mint(graph, safe)
    issued.append(pending)
    store = ActionCapabilities(graph)
    other = ActionCapabilities(ProjectGraph(graph.database, graph.scope, private))
    assert other.reserve(pending, None, 101.)[1]['outcome'] == 'unknown'
    before = graph.mutation_token()
    with patch.object(action_history, 'append', side_effect=RuntimeError('fixture reserve rollback')):
        rejected(RuntimeError, lambda: store.reserve(pending, None, 101.))
    assert graph.mutation_token() == before
    reserved, response = store.reserve(pending, None, 101.)
    assert response is None and reserved['state'] == 'reserved'
    assert tap(service, pending)['outcome'] == 'ambiguous'
    raw = b''.join(bytes(row[0]) for row in admin.execute('SELECT body FROM agentos.journal WHERE workspace_id=%s', (graph.scope.workspace,)))
    assert str(reserved['claim_token']).encode() not in raw
    for nonce in issued:
        assert nonce.encode() not in raw and hashlib.sha256(nonce.encode()).hexdigest().encode() not in raw
    return safe, reserved, pending


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix='aos-actions-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        blobs = BlobStore(root / 'bodies')
        scope, reader, project, private = scoped_identity(admin, 'native action proof')
        host = IdentityAdmin(admin).host(scope.workspace, 'fixture')
        IdentityAdmin(admin).bind_checkout(scope.workspace, host, f'/fixture/{project}', project)
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        original_bool = attention.policy_mod.get_bool
        def enabled(key, *args, **kwargs):
            return True if key == 'notify.safe_notification_actions' else original_bool(key, *args, **kwargs)
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, reading), \
                    patch.object(attention.policy_mod, 'get_bool', side_effect=enabled), \
                    patch.object(MissionService, 'show', lambda bound, mission_id: bound._mission_row(mission_id)):
                safe, claim, nonce = checks(admin, service, reading, private)
                unreserved = mint(service.graph, safe)
                assert recovery.verify(admin, scope.workspace, blobs)['healthy']
                with admin.transaction():
                    admin.execute("UPDATE agentos.notification_actions SET claim_token=gen_random_uuid() WHERE state='reserved'")
                    with admin.transaction():
                        assert not action_history.comparison(admin, scope.workspace)['equal']
                    raise psycopg.Rollback()
                with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, restored_blobs):
                    restored_db = Database(make_conninfo(restored.info.dsn, user='aos_runtime'))
                    try:
                        graph = ProjectGraph(restored_db, scope, project)
                        old = ActionCapabilities(graph)
                        recovery.fence_project(restored_db, scope, project, reason='disposable restored action')
                        assert old.reserve(nonce, None, 101.)[1]['outcome'] == 'stale_state'
                        assert old.reserve(unreserved, None, 101.)[1]['outcome'] == 'stale_state'
                        with graph.transaction() as tx:
                            rejected(StorageError, lambda: old.validate(tx.conn, claim))
                        assert recovery.verify(restored, scope.workspace, restored_blobs)['healthy']
                    finally:
                        restored_db.close()
                # A restore between reservation and service execution invalidates the bound callback.
                row = create(service, 'native-action-fence')
                decision, _ = offer(service, row)
                pending = mint(service.graph, decision)
                reserved, _ = ActionCapabilities(service.graph).reserve(pending, None, 101.)
                recovery.fence_project(database, scope, project, reason='disposable mid-action fence')
                rejected(StorageError, lambda: action_consume.invoke(service, ActionCapabilities(service.graph), reserved))
                assert not service.graph.neighbors(decision.id, edge_type='answers', direction='in')
        finally:
            database.close()
        return dict(schema='agentos.action-proof.v1', native_service_defer=True, concurrent_single_use=True,
            response_loss_ambiguous=True, owner_and_project_denials=True, nonce_and_claim_material_private=True,
            atomic_receipts=True, cold_restore_and_mid_callback_fence=True, sqlite_fallback=False,
            providers_invoked=False, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
