"""Start the unmodified serve CLI and its real worker child on disposable PG."""

import os
import sys

# tools/operator.py must not shadow the standard library on direct execution.
if __name__ == "__main__" and sys.path and os.path.realpath(sys.path[0]) == os.path.dirname(
        os.path.realpath(__file__)):
    sys.path.pop(0)

import argparse
from http.client import HTTPConnection
import json
from pathlib import Path
import signal
import socket
import subprocess
from tempfile import TemporaryDirectory
import time

# Wedge detectors, not targets. A correct worker reached its canary barrier
# in about 4 s on a Mac but missed the old shared 45 s bound on a CPU-starved
# Fly gate Machine (deploy gate 2026-11-05, candidate 985de256); with
# docker --cpus=0.2 it took 61.5 s. The project reads get their own bound so
# a slow startup cannot spend their time.
READY_SECONDS = 150
PROJECT_READ_SECONDS = 60


def prove(checkout, binaries):
    sys.path.insert(0, str(checkout))
    from psycopg.conninfo import make_conninfo
    from agentos.storage.identity import IdentityAdmin
    from agentos.worker import read_heartbeat
    from tools.postgres_rehearsal import native_fixture, scoped_identity
    from tools.postgres_service_jobs_proof import seed

    def private(path, body):
        path.write_text(body)
        path.chmod(0o600)
        return str(path)

    with TemporaryDirectory(prefix='aos-cli-startup-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory).resolve()
        state, home = root / 'state', root / 'home'
        state.mkdir(mode=0o700)
        home.mkdir(mode=0o700)
        repo = seed(root)
        scope, _, project, second = scoped_identity(admin, 'real CLI startup')
        catalog = IdentityAdmin(admin)
        third = catalog.project(scope.workspace, 'third CLI project')
        catalog.membership(scope.workspace, third, scope.principal, 'owner')
        projects = [str(value) for value in (project, second, third)]
        host = catalog.host(scope.workspace, 'disposable CLI host')
        catalog.bind_checkout(scope.workspace, host, str(repo), project)
        config = {'version': 1, 'workspace': str(scope.workspace), 'principal': str(scope.principal),
            'project': str(project), 'host': str(host), 'blobs_dir': str(root / 'blobs'),
            'dsn_file': private(root / 'runtime.dsn', make_conninfo(dsn, user='aos_runtime')),
            'backup_dsn_file': private(root / 'backup.dsn', dsn), 'postgres_bin': str(binaries),
            'browser_login': 'fixture@example.invalid', 'worker_projects': projects}
        selected = private(root / 'postgres.json', json.dumps(config))
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
        # Only explicitly supplied fixture environment reaches either process.
        # Existing disabled-engine controls exercise the actual empty canary
        # cycle. No policy, canary, supervisor, or CLI function is patched.
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(home), 'TMPDIR': str(root),
            'PYTHONPATH': str(checkout), 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUNBUFFERED': '1',
            'AGENTOS_STATE_ROOT': str(state), 'AGENTOS_POSTGRES_CONFIG': selected,
            'AGENTOS_DISABLED_ENGINES': 'codex,claude,grok,hermes,opencode,kimi,muse',
            'AGENTOS_BACKUP_MIRROR': str(root / 'mirror'), 'AGENTOS_BRAIN_REPO': str(repo)}
        worker_pid = None
        with (root / 'process.log').open('w+') as log:
            process = subprocess.Popen([sys.executable, '-B', '-m', 'agentos', 'serve',
                '--port', str(port), '--ts-identity', 'fixture@example.invalid'],
                cwd=checkout, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            try:
                deadline, reached_http, beat = time.monotonic() + READY_SECONDS, False, None
                while time.monotonic() < deadline:
                    assert process.poll() is None, 'serve CLI exited during startup'
                    client = HTTPConnection('127.0.0.1', port, timeout=2)
                    try:
                        client.request('GET', '/api/v1/work?limit=1',
                            headers={'Tailscale-User-Login': 'fixture@example.invalid'})
                        response = client.getresponse()
                        payload = json.loads(response.read())
                        reached_http = response.status == 200 and 'work' in payload
                    except (OSError, ValueError):
                        pass
                    finally:
                        client.close()
                    beat = read_heartbeat(state)
                    if reached_http and beat and beat['canaries_ready']:
                        worker_pid = beat['pid']
                        assert set(beat.get('projects', [])) == set(projects), 'worker heartbeat does not cover all three configured projects'
                        break
                    time.sleep(0.2)
                assert worker_pid and worker_pid != process.pid, (
                    f'real worker did not become ready in {READY_SECONDS} s: http={reached_http} '
                    f'startup={beat and beat.get("startup")}')
                # Owner decision 2026-09-12: serve creates no backups on its own.
                assert not list((state / 'backups').glob('postgres-*')), 'serve created an automatic backup set'
                observed = subprocess.check_output(['/bin/ps', '-p', str(worker_pid), '-o', 'ppid=,command='], text=True).strip()
                assert int(observed.split()[0]) == process.pid and '-m agentos worker' in observed, observed
                deadline = time.monotonic() + PROJECT_READ_SECONDS
                for selected_project in projects:
                    while True:
                        client = HTTPConnection('127.0.0.1', port, timeout=5)
                        try:
                            client.request('GET', '/api/v1/work?limit=1&project_id=' + selected_project,
                                headers={'Tailscale-User-Login': 'fixture@example.invalid'})
                            response = client.getresponse()
                            payload = json.loads(response.read())
                            if response.status == 200 and 'work' in payload:
                                break
                            assert (response.status == 503 and payload.get('error') == 'work_refresh_pending'
                                    and time.monotonic() < deadline), (response.status, payload)
                        finally:
                            client.close()
                        time.sleep(0.1)
                process.send_signal(signal.SIGINT)
                assert process.wait(timeout=20) == 0, 'serve CLI failed shutdown'
                assert subprocess.run(['/bin/ps', '-p', str(worker_pid)], capture_output=True).returncode != 0, 'worker survived serve shutdown'
                log.seek(0)
                output = log.read()
                assert 'Traceback' not in output, output[-6000:]
                assert not (state / 'graph.sqlite3').exists() and not (state / 'operational.db').exists()
            except BaseException:
                log.seek(0)
                print(log.read()[-8000:], file=sys.stderr)
                raise
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)
                    try:
                        process.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                if worker_pid:
                    try:
                        os.kill(worker_pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
        return {'schema': 'agentos.cli-startup-proof.v1', 'serve_cli': True, 'real_supervised_worker_cli': True,
            'worker_canary_barrier': True, 'authenticated_http': True, 'native_startup_backup': True,
            'worker_stopped_with_server': True, 'worker_project_count': 3, 'provider_calls': 0, 'production_connected': False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--postgres-bin', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(prove(args.checkout.resolve(), args.postgres_bin), indent=2))
