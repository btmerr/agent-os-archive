#!/usr/bin/env python3
"""Serve real Library assets and source reads with disposable, read-only state.

Usage: python3 -B tools/preview_library.py --sources /private/source-config.json
The config uses version 1 and projects.local. The preview runs on a disposable
PostgreSQL cluster that stops with it. No production state is opened.
"""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from http.server import ThreadingHTTPServer

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sources', required=True, type=Path)
    parser.add_argument('--port', type=int, default=8768)
    parser.add_argument('--tailscale-login', help='Require this Tailscale Serve identity on every read')
    args = parser.parse_args()
    from agentos.storage.runtime import private_text
    config = json.loads(private_text(args.sources))
    with ExitStack() as resources:
        root = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix='agentos-library-preview-'))).resolve()
        os.environ['AGENTOS_STATE_ROOT'] = str(root)
        os.environ.pop('AGENTOS_POSTGRES_CONFIG', None)
        from psycopg.conninfo import make_conninfo
        from agentos.oracle.jobs import Jobs
        from agentos.service import MissionService
        from agentos.server import make_handler
        from agentos.storage.blobs import BlobStore
        from agentos.storage.database import Database
        from agentos.storage.identity import IdentityAdmin
        from agentos.storage.project_graph import ProjectGraph
        from agentos.storage.runtime import http_authority
        from agentos.storage.service import PostgresServicePersistence
        from tests.native_case import postgres_binaries
        from tools.postgres_rehearsal import native_fixture, scoped_identity
        dsn, admin = resources.enter_context(native_fixture(postgres_binaries()))
        scope, _reader, project, _private = scoped_identity(admin, 'Library preview')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        resources.callback(database.close)
        graph = ProjectGraph(database, scope, project)
        # The native server serves only the host's one linked browser login.
        login = args.tailscale_login or 'preview@example.invalid'
        graph.runtime_config = {'browser_login': login}
        # The config names the previewed project "local"; the native store
        # keys sources by workspace and project.
        projects = config.get('projects') if isinstance(config, dict) else None
        local = projects.get('local', []) if isinstance(projects, dict) else []
        path = root / 'library-sources.json'
        path.write_text(json.dumps(dict(version=config.get('version') if isinstance(config, dict) else None,
                                        projects={f'{scope.workspace}/{project}': local})))
        path.chmod(0o600)
        jobs = Jobs()
        resources.callback(jobs.close)
        persistence = PostgresServicePersistence(graph, blobs=BlobStore(root / 'blobs'), notification_channels=[],
                                                 host=IdentityAdmin(admin).host(scope.workspace, 'Library preview'))
        resources.callback(persistence.notifier.close)
        service = MissionService(graph, state_root=root, engines={}, oracle_transports={}, persistence=persistence)
        base = make_handler(service, jobs, ts_identity=login, **http_authority(graph))
        resources.callback(base.close_contexts)

        class ReadOnlyPreview(base):
            def parse_request(self):
                # Without --tailscale-login, stand in for the Tailscale proxy,
                # which names the one linked login on every request.
                if not super().parse_request():
                    return False
                if not args.tailscale_login and not self.headers.get('Tailscale-User-Login'):
                    self.headers['Tailscale-User-Login'] = login
                return True

            def do_GET(self):
                if (args.tailscale_login
                        and self.headers.get('Tailscale-User-Login') != args.tailscale_login):
                    return self._send_json({'error': 'preview.identity_required'}, status=403)
                super().do_GET()

            def do_POST(self):
                self._send_json({'error': 'preview.read_only'}, status=405)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', args.port), ReadOnlyPreview)
        print(f'Library review: http://127.0.0.1:{server.server_address[1]}/work#/library', flush=True)
        # Stop on SIGTERM as on Ctrl-C, so the disposable cluster stops too.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        with server:
            server.serve_forever()


if __name__ == '__main__':
    main()
