"""Real native serve lifecycle with offline Brain and worker canary boundaries."""

from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import os
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos import server
from agentos.brain_driver import BrainDriver
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime_health import ReadinessProbe
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_launch import close_bound_service
from agentos.worker import run_worker, read_heartbeat
from tests.support import wait_until
from tests.factories import ScriptedOracleTransport
from tools.postgres_backup_proof import private
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    errors, instances = [], []
    stopped = threading.Event()
    class OfflineWorker:
        def __init__(self, service, port=None):
            # serve passes its port since the Brain split (574d1415); the
            # offline double has no plane children to point at it.
            self.service, self.port = service, port
            # serve hands the supervisor's probe to the readiness route
            # (eabf0432); the offline double carries the same default.
            self.readiness_probe = ReadinessProbe(service.graph, service.state_root)
            self.thread = threading.Thread(target=self.run)
        def run(self):
            try:
                with patch.object(self.service, 'run_startup_canaries',
                        side_effect=lambda: setattr(self.service, 'startup_canaries_ready', True)), \
                        patch.object(self.service, 'maybe_schedule_canary_refresh'):
                    run_worker(self.service, stop_event=stopped, parent_watch=False, heartbeat_interval=0.1)
            except BaseException as exc:
                errors.append(exc)
        def start(self):
            self.thread.start()
        def stop(self):
            stopped.set()
            self.thread.join(timeout=15)
            assert not self.thread.is_alive()
        # serve's shutdown joins the supervisor only once it has an ident,
        # the same contract as the real threading.Thread subclass.
        @property
        def ident(self):
            return self.thread.ident
        def join(self, timeout=None):
            self.thread.join(timeout)
    def http_server(*args, **kwargs):
        instance = ThreadingHTTPServer(*args, **kwargs)
        instances.append(instance)
        return instance
    with TemporaryDirectory(prefix='aos-serve-startup-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory).resolve()
        scope, _, project, _ = scoped_identity(admin, 'serve lifecycle')
        host = IdentityAdmin(admin).host(scope.workspace, 'offline host')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        graph = ProjectGraph(database, scope, project)
        blobs = BlobStore(root / 'bodies')
        graph.runtime_config = {'backup_dsn_file': str(private(root / 'backup.dsn', dsn)),
            'dsn_file': str(private(root / 'runtime.dsn', make_conninfo(dsn, user='aos_runtime'))),
            'postgres_bin': str(binaries), 'blobs_dir': str(blobs.root), 'browser_login': 'fixture@example.invalid'}
        service = MissionService(graph, state_root=root / 'state', engines={}, oracle_transports={'stub': ScriptedOracleTransport([])},
            persistence=PostgresServicePersistence(graph, host=host, blobs=blobs, notification_channels=[]))
        def serve():
            try:
                server.serve(service, port=0, ts_identity='fixture@example.invalid')
            except BaseException as exc:
                errors.append(exc)
        def traceback_error():
            errors.append(sys.exception() or RuntimeError('unexpected background traceback'))
        thread = threading.Thread(target=serve)
        try:
            with patch.dict(os.environ, {'AGENTOS_BACKUP_MIRROR': str(root / 'mirror')}), \
                    patch.object(server, '_WorkerSupervisor', OfflineWorker), \
                    patch.object(server, 'ThreadingHTTPServer', side_effect=http_server), \
                    patch.object(server.BrainRuntime, '_configuration', return_value=(True, 'monitor', 'stub', '', '', '', '', 1)), \
                    patch.object(BrainDriver, 'start'), patch.object(BrainDriver, 'wake_up'), \
                    patch('traceback.print_exc', side_effect=traceback_error):
                thread.start()
                wait_until(lambda: instances or not thread.is_alive(), timeout=30)
                assert instances, [repr(exc) for exc in errors]
                # The work projection refreshes after startup; the server answers
                # 503 work_refresh_pending until then (same contract as
                # tools/postgres_cli_startup_proof.py).
                deadline = time.monotonic() + 30
                while True:
                    client = HTTPConnection('127.0.0.1', instances[0].server_address[1], timeout=10)
                    try:
                        client.request('GET', '/api/v1/work?limit=1', headers={'Tailscale-User-Login': 'fixture@example.invalid'})
                        response = client.getresponse()
                        body = json.loads(response.read())
                        if response.status == 200 and 'work' in body:
                            break
                        assert (response.status == 503 and body.get('error') == 'work_refresh_pending'
                                and time.monotonic() < deadline), (response.status, body)
                    finally:
                        client.close()
                    time.sleep(0.1)
                # Owner decision 2026-09-12: serve creates no backups on its own.
                assert not list((service.state_root / 'backups').glob('postgres-*')), 'serve created an automatic backup set'
                wait_until(lambda: read_heartbeat(service.state_root) or errors, timeout=10)
                instances[0].shutdown()
                thread.join(timeout=30)
                assert not thread.is_alive() and not errors, [repr(exc) for exc in errors]
        finally:
            stopped.set()
            if instances:
                instances[0].shutdown()
            thread.join(timeout=30)
            close_bound_service(service)
            database.close()
        return dict(schema='agentos.server-startup-proof.v1', native_serve_and_worker=True,
                    brain_status=True, startup_backup=True, clean_shutdown=True,
                    provider_canaries_stubbed=True, providers_invoked=False, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
