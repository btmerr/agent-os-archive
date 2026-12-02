#!/usr/bin/env python3
"""Local review-flow fixture using real routes/assets and disposable graph state.

The graph is a disposable native PostgreSQL store, started and removed with the
fixture. The generated state folder is a test fixture, never a production state root.
Create drop-save-once in it to simulate a committed save whose response is lost.
"""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import signal
import socket
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8770)
    args = parser.parse_args()
    with ExitStack() as resources:
        root = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix='library-review-browser-'))).resolve()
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
        from agentos.storage.workflow import WorkflowStore
        from tests.native_case import postgres_binaries
        from tools.postgres_rehearsal import native_fixture, scoped_identity
        dsn, admin = resources.enter_context(native_fixture(postgres_binaries()))
        scope, _reader, project, _private = scoped_identity(admin, 'Library review browser proof')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        resources.callback(database.close)
        graph = ProjectGraph(database, scope, project)
        # The native server serves only the host's one linked browser login.
        login = 'fixture@example.invalid'
        graph.runtime_config = {'browser_login': login}
        sources = root / 'sources'
        sources.mkdir()
        (sources / 'proposals.md').write_text('# Review workflow fixture\n\n## Recurring Work\n\nLet an owner schedule Work, pause future runs, and approve each occurrence.\n\n## Work handoff history\n\nKeep a navigable history across sessions.\n')
        config = root / 'library-sources.json'
        config.write_text(json.dumps(dict(version=1, projects={f'{scope.workspace}/{project}':[
            dict(id='proof', name='Browser proof fixtures', root=str(sources), mode='folder')]})))
        config.chmod(0o600)
        graph.put_node('Idea', {'title':'Scheduled Work (fixture)','text':'Create scheduled occurrences. Pause and resume are not specified.','status':'queued'}, {'creator':'fixture'})
        graph.put_node('Conversation', {'title':'Weekly research review (fixture)'}, {'creator':'fixture'})
        # The native store creates a Mission only through the workflow.
        WorkflowStore(database).create(scope, project, mission_id='fixture-mission', goal='Notification scheduling (fixture)',
                                       key='fixture-mission', mission_payload={'goal':'Notification scheduling (fixture)'})
        jobs = Jobs()
        persistence = PostgresServicePersistence(graph, blobs=BlobStore(root / 'blobs'), notification_channels=[],
                                                 host=IdentityAdmin(admin).host(scope.workspace, 'Library review browser proof'))
        resources.callback(persistence.notifier.close)
        service = MissionService(graph, state_root=root, engines={}, oracle_transports={}, persistence=persistence)
        base = make_handler(service, jobs, ts_identity=login, **http_authority(graph))
        resources.callback(base.close_contexts)

        class Handler(base):
            def parse_request(self):
                # Stand in for the Tailscale proxy, which names the login on every request.
                if not super().parse_request():
                    return False
                if not self.headers.get('Authorization') and not self.headers.get('Tailscale-User-Login'):
                    self.headers['Tailscale-User-Login'] = login
                return True

            def do_POST(self):
                if not re.fullmatch(r'/api/v1/library/materials/[0-9a-f]{32}/(reviews|idea-draft(?:/(?:link-existing|promotion))?)', self.path):
                    return self._send_json({'error':'fixture.review_only'}, status=405)
                flag = root / 'drop-save-once'
                if not flag.exists():
                    return super().do_POST()
                # A native request runs in a per-project handler that shares
                # this connection's state, so hold its response here.
                connection, self.wfile = self.wfile, io.BytesIO()
                try:
                    super().do_POST()
                finally:
                    response, self.wfile = self.wfile.getvalue(), connection
                try:
                    value = json.loads(response.partition(b'\r\n\r\n')[2])
                except ValueError:
                    value = None
                if isinstance(value, dict) and any(k in value for k in ('review','draft','link_id','result')) and flag.exists():
                    flag.unlink()
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                self.wfile.write(response)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1',args.port), Handler)
        print(json.dumps({'url':f'http://127.0.0.1:{args.port}/work#/library?view=review',
                          'fixture_root':str(root)}), flush=True)
        # Stop on SIGTERM as on Ctrl-C, so the disposable cluster stops too.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        try:
            with server:
                server.serve_forever()
        finally:
            jobs.close()


if __name__ == '__main__':
    main()
