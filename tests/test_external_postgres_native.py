"""End-to-end proof of the external database move on two disposable PostgreSQL 18 servers.

A "core" cluster laid out like the live one (socket-only DSNs, trust on the
local socket, every TCP line rejected) streams to a "database Machine"
server that accepts only scram over TLS from listed addresses. The test runs
the runbook's commands in order: replication secret, replication role, core
pg_hba change, base backup, prepare, check, cutover, the supervisor's
postgres child in external mode, the read-only login, rollback and
unfence. Both servers live in a private /tmp directory and listen only on
127.0.0.1 ports chosen at run time; no live state root, DSN or cluster is
read.
"""

import io
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from agentos import core_supervisor as core
from agentos import external_postgres as ext
from tests.native_case import postgres_binaries
from tests.support import wait_until

ROOT = Path(__file__).resolve().parents[1]
# On macOS the postmaster aborts ("became multithreaded during startup")
# unless the locale is fixed (agentos/storage/disposable_cluster.py).
C_LOCALE = {**os.environ, 'LC_ALL': 'C', 'LANG': 'C'}


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def private(path, text):
    path.write_text(text)
    path.chmod(0o600)
    return path


class ExternalPostgresNativeTest(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.psycopg = psycopg
        self.bins = postgres_binaries()
        # Unix socket paths must stay short, so the servers live under /tmp.
        self.base = Path(tempfile.mkdtemp(prefix='aos-ext-', dir='/tmp')).resolve()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = self.base / 'state'
        self.root.mkdir(mode=0o700)
        self.cluster = self.root / 'cluster'
        self.data = self.cluster / 'data'
        self.core_port, self.db_port = free_port(), free_port()
        self.run_tool('initdb', '-D', self.data, '--no-locale', '--encoding=UTF8', '-U', 'aos_restore_ab',
                      '--auth-local=trust', '--auth-host=scram-sha-256')
        # The live core's rules: trust on the socket, every TCP connection rejected.
        private(self.data / 'pg_hba.conf',
                'local all all trust\nhost all all all reject\nhost replication all all reject\n')
        self.start_core()
        self.addCleanup(self.stop_core)
        self.local_admin = f'host={self.cluster} port={self.core_port} dbname=postgres user=aos_restore_ab'
        with psycopg.connect(self.local_admin, autocommit=True) as conn:
            conn.execute('CREATE ROLE aos_runtime LOGIN')
            conn.execute('CREATE SCHEMA agentos')
            conn.execute('CREATE TABLE agentos.journal(id serial PRIMARY KEY, note text)')
            conn.execute('GRANT USAGE ON SCHEMA agentos TO aos_runtime')
            conn.execute('GRANT SELECT, INSERT ON agentos.journal TO aos_runtime')
            conn.execute('GRANT USAGE ON SEQUENCE agentos.journal_id_seq TO aos_runtime')
        self.local_runtime = f'user=aos_runtime dbname=postgres host={self.cluster} port={self.core_port}'
        private(self.root / 'postgres.json', json.dumps({
            'version': 1, 'runtime_role': 'aos_runtime', 'data_dir': str(self.data),
            'blobs_dir': str(self.root / 'blobs'),
            'dsn_file': str(private(self.root / 'runtime.dsn', self.local_runtime)),
            'backup_dsn_file': str(private(self.root / 'admin.dsn', self.local_admin))}))
        self.db = self.base / 'db'
        self.conf, self.db_data, self.tls = self.db / 'conf', self.db / 'pgdata', self.db / 'tls'
        for directory in (self.db, self.conf, self.tls):
            directory.mkdir(mode=0o700)
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-subj', '/CN=agentos-db.internal', '-keyout', self.tls / 'server.key',
                        '-out', self.tls / 'server.crt'], check=True, capture_output=True)
        (self.tls / 'server.key').chmod(0o600)
        self.standby = None
        self.addCleanup(self.stop_standby)
        self.outputs = []

    def run_tool(self, name, *argv, **kwargs):
        return subprocess.run([str(self.bins / name), *map(str, argv)], check=True,
                              capture_output=True, env=C_LOCALE, **kwargs)

    def start_core(self):
        self.run_tool('pg_ctl', '-D', self.data, '-l', self.base / 'core.log', '-w', '-t', '30', '-o',
                      f'-k {self.cluster} -h 127.0.0.1 -p {self.core_port} -c fsync=off', 'start')

    def stop_core(self):
        if (self.data / 'postmaster.pid').exists():
            subprocess.run([str(self.bins / 'pg_ctl'), '-D', str(self.data), '-m', 'fast', 'stop'],
                           capture_output=True, env=C_LOCALE)

    def stop_standby(self):
        if self.standby is not None and self.standby.poll() is None:
            self.standby.send_signal(signal.SIGQUIT)
            self.standby.wait(timeout=30)

    def wait_ready(self, port):
        wait_until(lambda: subprocess.run([str(self.bins / 'pg_isready'), '-q', '-h', '127.0.0.1', '-p',
                                           str(port)]).returncode == 0,
                   interval=0.2, describe=lambda: 'server did not start; see ' + str(self.db / 'standby.log'))

    def record(self, value):
        self.outputs.append(json.dumps(value, default=str))
        return value

    def read_password_files(self):
        found = {}
        for path in (*self.root.glob('*.pgpass'), self.conf / 'replication.pgpass'):
            line = path.read_text().strip()
            found[path.name] = ext._fields(line)[4]
        return found

    def test_move_to_an_external_server_and_back(self):
        psycopg = self.psycopg
        # On the database Machine: a replication password kept there, its verifier out.
        verifier = io.StringIO()
        ext.db_replication_secret(conf=self.conf, out=verifier)
        self.record(verifier.getvalue())
        # On the core: the replication login and the one marked pg_hba line.
        self.record(ext.replication_role(self.root, verifier.getvalue().strip()))
        self.record(ext.hba_replication(self.root, '127.0.0.1'))
        with psycopg.connect(self.local_runtime, autocommit=True) as conn:
            conn.execute("INSERT INTO agentos.journal(note) VALUES ('before the copy')")

        def basebackup(argv, env, check):
            return subprocess.run([str(self.bins / argv[0]), *argv[1:]], env=env, check=check,
                                  capture_output=True)
        self.record(ext.db_basebackup('127.0.0.1', data=self.db_data, conf=self.conf,
                                      port=self.core_port, run=basebackup))
        private(self.conf / 'pg_hba.conf', ext.db_hba(['127.0.0.1']))
        argv = ext.db_server_argv(data=self.db_data, conf=self.conf, tls=self.tls, port=self.db_port,
                                  environ={'FLY_PRIVATE_IP': '::1'})
        with open(self.db / 'standby.log', 'w') as log:
            self.standby = subprocess.Popen([str(self.bins / 'postgres'), *argv[1:]], stdout=log,
                                            stderr=subprocess.STDOUT, env=C_LOCALE)
        self.wait_ready(self.db_port)

        # Staging: passwords generated here, verifiers sent to the primary and streamed.
        self.record(ext.prepare(self.root, host='127.0.0.1', port=self.db_port))
        def caught_up():
            try:
                status = self.record(ext.check(self.root))
            except psycopg.OperationalError:
                return None  # the verifiers may not have streamed yet
            return status if status['replay_lag_bytes'] == 0 else None
        status = wait_until(caught_up, interval=0.5, describe='the standby did not catch up with the primary')
        self.assertEqual(status['replay_lag_bytes'], 0)
        self.assertEqual(status['logins']['runtime'], {'user': 'aos_runtime', 'ssl': True, 'in_recovery': True})
        self.assertEqual(status['logins']['admin']['user'], 'aos_restore_ab')
        # The standby refuses a plain TCP login and one without channel binding over TLS.
        with self.assertRaises(psycopg.OperationalError):
            psycopg.connect(f'host=127.0.0.1 port={self.db_port} dbname=postgres user=aos_runtime '
                            f'sslmode=disable passfile={self.root / "runtime.pgpass"}')

        # From here on, no login or readiness probe may fail authentication.
        log_mark = len((self.db / 'standby.log').read_text())

        # Cutover: fence, catch up, promote, switch postgres.json.
        result = self.record(ext.cutover(self.root, wait_seconds=30))
        self.assertTrue(result['promoted'])
        self.assertEqual(result['replication_slot'], 'dropped')
        self.assertEqual(json.loads((self.root / 'postgres.json').read_text())['mode'], 'external')
        self.assertEqual(json.loads((self.root / ext.LOCAL_BACKUP).read_text()).get('mode', 'local'), 'local')
        with self.assertRaisesRegex(psycopg.OperationalError, 'not currently accepting connections'):
            psycopg.connect(self.local_runtime)
        runtime_dsn = (self.root / 'runtime-external.dsn').read_text().strip()
        self.assertNotIn('password', runtime_dsn)
        with psycopg.connect(runtime_dsn, autocommit=True) as conn:
            self.assertTrue(conn.pgconn.ssl_in_use)
            self.assertEqual(conn.execute('SELECT note FROM agentos.journal').fetchall(), [('before the copy',)])
            conn.execute("INSERT INTO agentos.journal(note) VALUES ('after cutover')")

        # The read-only login: its password stays in its own file, the DSN names the file.
        from agentos.storage import deploy_state
        config = json.loads((self.root / 'postgres.json').read_text())
        admin_dsn = (self.root / 'admin-external.dsn').read_text().strip()
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            readonly = deploy_state.readonly_login(conn, self.root / 'readonly.dsn', config)
        readonly_dsn = readonly.read_text().strip()
        self.assertIn(f'passfile={self.root / "readonly.pgpass"}', readonly_dsn)
        self.assertNotIn('password', readonly_dsn)
        with psycopg.connect(readonly_dsn) as conn:
            self.assertEqual(conn.info.user, 'aos_readonly')
            self.assertEqual(conn.execute('SELECT count(*) FROM agentos.journal').fetchone()[0], 2)

        # The supervisor in external mode: the old cluster is stopped and stays stopped.
        self.stop_core()
        plan = core.make_plan(self.root)
        core.validate_plan(plan)
        self.assertEqual(plan['postgres_external']['port'], self.db_port)
        env = {**os.environ, 'PATH': f'{self.bins}:{os.environ.get("PATH", "")}',
               ext.MODE_ENV: 'external', 'AGENTOS_STATE_ROOT': str(self.root)}
        env.pop('AGENTOS_POSTGRES_CONFIG', None)
        child = subprocess.Popen([sys.executable, '-B', '-P', '-m', 'agentos.core_supervisor',
                                  '--state-root', str(self.root), '--child', 'postgres'],
                                 cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            time.sleep(3)
            self.assertIsNone(child.poll(), child.stdout.read1().decode() if child.poll() is not None else '')
            self.assertFalse((self.data / 'postmaster.pid').exists())
            with mock.patch.dict(os.environ, {'PATH': env['PATH']}):
                self.assertTrue(core.application_ready(core.Child(**plan['children'][0]), child, plan))
        finally:
            child.terminate()
            child.wait(timeout=10)
            child.stdout.close()
        self.assertFalse((self.data / 'postmaster.pid').exists())

        # Rollback: fence the external server, select the kept local configuration.
        self.record(ext.rollback(self.root))
        self.assertEqual(json.loads((self.root / 'postgres.json').read_text()).get('mode', 'local'), 'local')
        with self.assertRaisesRegex(psycopg.OperationalError, 'not currently accepting connections'):
            psycopg.connect(runtime_dsn)
        self.start_core()
        self.record(ext.unfence_local(self.root))
        with psycopg.connect(self.local_runtime) as conn:
            # A write made after cutover lives only on the external server.
            self.assertEqual(conn.execute('SELECT note FROM agentos.journal').fetchall(), [('before the copy',)])
        self.record(ext.hba_replication(self.root, None))

        # No password reached any command output, DSN file or server log.
        passwords = self.read_password_files()
        self.assertEqual(set(passwords), {'runtime.pgpass', 'admin.pgpass', 'readonly.pgpass',
                                          'replication.pgpass'})
        visible = [*self.outputs, *(p.read_text() for p in self.root.glob('*.dsn')),
                   *(p.read_text() for p in self.root.glob('*.json')),
                   (self.db / 'standby.log').read_text(), (self.base / 'core.log').read_text(),
                   (self.db_data / 'postgresql.auto.conf').read_text()]
        for name, password in passwords.items():
            for text in visible:
                self.assertNotIn(password, text, name)
        # After staging, no login or readiness probe failed authentication.
        later = (self.db / 'standby.log').read_text()[log_mark:]
        for failure in ('password authentication failed', 'pg_hba.conf rejects', 'no pg_hba.conf entry'):
            self.assertNotIn(failure, later)


if __name__ == '__main__':
    unittest.main()
