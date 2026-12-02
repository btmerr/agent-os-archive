"""Prove scoped webhook adoption and token fencing without contacting GitHub."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from http.server import ThreadingHTTPServer
import hashlib
import hmac
import http.client
import json
import os
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.github_app import GitHubAppClient, GitHubAppError, GitHubWebhookReceiver
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.github_runtime import binding, verify
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.recovery import fence_project
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli


def http_checks(graph, admin, root, raw):
    from agentos.oracle.jobs import Jobs
    from agentos.server import make_handler
    from agentos.service import MissionService
    from agentos.storage.bearer import PostgresPrincipalStore
    from agentos.storage.replay import RequestReplay
    from agentos.storage.service import PostgresServicePersistence

    host = IdentityAdmin(admin).host(graph.scope.workspace, 'webhook fixture')
    persistence = PostgresServicePersistence(graph, host=host, notification_channels=[], blobs=graph.blobs)
    service = MissionService(graph, state_root=root / 'state', engines={}, oracle_transports={}, persistence=persistence)
    jobs = Jobs(service)
    principals = PostgresPrincipalStore(graph.database, graph.scope.workspace)
    replay = RequestReplay(graph.database, lambda _: graph.scope)
    try:
        handler = make_handler(service, jobs, ts_identity='fixture@example.invalid', principal_store=principals, request_replay=replay)
        with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server, patch.dict(os.environ, {'AGENTOS_GITHUB_WEBHOOK_SECRET': 'fixture-secret'}):
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                headers = {'X-GitHub-Delivery': 'http-delivery', 'X-GitHub-Event': 'installation'}
                connection.request('POST', '/api/v1/github/webhook', raw, headers)
                response = connection.getresponse()
                assert response.status == 401
                response.read()
                # The refusal precedes body reading, so the server closes that connection.
                connection.close()
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                headers['X-Hub-Signature-256'] = 'sha256=' + hmac.new(b'fixture-secret', raw, hashlib.sha256).hexdigest()
                connection.request('POST', '/api/v1/github/webhook', raw, headers)
                response = connection.getresponse()
                assert response.status == 200, response.read()
                assert json.loads(response.read())['accepted']
                connection.close()
                assert not list(root.rglob('*.sqlite3')) and not list(root.rglob('operational.db'))
            finally:
                server.shutdown()
                thread.join(timeout=5)
    finally:
        jobs.close()
        service.notifier.close()


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo
    denied = (StorageError, psycopg.errors.InsufficientPrivilege)

    with TemporaryDirectory(prefix='aos-github-proof-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, 'native github', provider='github', provider_repository_id='42')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        blobs = BlobStore(root / 'blobs')
        graph = ProjectGraph(database, scope, project, blobs=blobs)
        receiver = GitHubWebhookReceiver(graph)
        install = dict(action='created', installation={'id': 91}, repositories=[{'id': 42, 'full_name': 'owner/repo'}])
        def deliver(delivery, payload=install, event='installation', target=receiver):
            return target.accept(delivery=delivery, event=event, raw=json.dumps(payload).encode())
        try:
            rejected(GitHubAppError, lambda: binding(graph, 'owner/repo'))
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: deliver('same-delivery'), range(4)))
            assert sum(not row['duplicate'] for row in results) == 1
            assert len({row['event_id'] for row in results}) == 1
            assert binding(graph, 42)[:2] == (91, 42)
            reader_graph = ProjectGraph(database, Scope(scope.workspace, reader), project, blobs=blobs)
            rejected(denied, lambda: deliver('reader', target=GitHubWebhookReceiver(reader_graph)))
            rejected(denied, lambda: binding(reader_graph, 42))
            unmapped = ProjectGraph(database, scope, private, blobs=blobs)
            rejected(GitHubAppError, lambda: deliver('unmapped', target=GitHubWebhookReceiver(unmapped)))
            rejected(GitHubAppError, lambda: deliver('wrong-repo', dict(installation={'id': 91},
                repository={'id': 43, 'full_name': 'private/repo'}), 'pull_request'))
            rejected(GitHubAppError, lambda: deliver('malformed', dict(installation={'id': 91}, repositories=[{}, {}])))
            # RLS denies direct unauthorized writes, not just Python APIs.
            with database.transaction(Scope(scope.workspace, reader)) as conn:
                rejected(psycopg.errors.InsufficientPrivilege, lambda: conn.execute(
                    'UPDATE github_bindings SET active=false WHERE workspace_id=%s', (scope.workspace,)))
            calls = []
            transport = SimpleNamespace(post=lambda *args, **kwargs: calls.append(kwargs) or SimpleNamespace(
                status_code=201, json=lambda: {'token': 'fixture-token', 'expires_at': '2099-01-01T00:00:00Z'}))
            client = GitHubAppClient(graph, SimpleNamespace(app_jwt=lambda **kwargs: 'fixture-jwt'), transport=transport)
            assert client.token_for_repository(42, {'checks': 'read'}) == 'fixture-token'
            assert client.token_for_repository('owner/repo', {'checks': 'read'}) == 'fixture-token'
            assert len(calls) == 1 and calls[0]['json']['repository_ids'] == [42]
            deliver('suspend', dict(action='suspend', installation={'id': 91}))
            rejected(GitHubAppError, lambda: client.token_for_repository(42, {'checks': 'read'}))
            assert deliver('same-delivery')['duplicate']
            rejected(GitHubAppError, lambda: binding(graph, 42))
            deliver('relink')
            fence_project(database, scope, project, reason='disposable restore fence')
            rejected(GitHubAppError, lambda: client.token_for_repository(42, {'checks': 'read'}))
            assert deliver('relink')['duplicate']
            rejected(GitHubAppError, lambda: binding(graph, 42))
            deliver('new-epoch-link')
            # A suspension arriving during token exchange must suppress the token.
            def suspended(*args, **kwargs):
                deliver('during-exchange', dict(action='suspend', installation={'id': 91}))
                return transport.post(*args, **kwargs)
            other = GitHubAppClient(graph, client.config, transport=SimpleNamespace(post=suspended))
            rejected(GitHubAppError, lambda: other.token_for_repository(42, {'checks': 'read'}))
            http_checks(graph, admin, root, json.dumps(install).encode())
            with admin.transaction():
                assert verify(admin, scope.workspace, blobs)['equal']
            references = [row[0] for row in admin.execute('SELECT payload_ref FROM agentos.github_deliveries')]
            with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, references) as (restored, restored_blobs):
                with restored.transaction():
                    assert verify(restored, scope.workspace, restored_blobs)['equal']
            IdentityAdmin(admin).revoke(scope.workspace, scope.principal)
            rejected(denied, lambda: deliver('revoked'))
        finally:
            database.close()
        return dict(native_webhooks=True, concurrent_deduplication=True, project_and_role_fencing=True,
            suspension_and_epoch_fencing=True, cold_restore=True, github_contacted=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
