"""External PostgreSQL mode: configuration, supervisor hooks and credential handling.

No database, network or real child process runs here; the native module
tests/test_external_postgres_native.py runs the same paths against real
PostgreSQL 18 servers.
"""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agentos import core_supervisor as core
from agentos import external_postgres as ext

HOST = 'agentos-db.internal'


def private(path, text):
    path.write_text(text)
    path.chmod(0o600)
    return path


class Recorder:
    """A psycopg-like connection that records statements and answers role lookups."""

    def __init__(self, roles=('aos_runtime', 'aos_restore_ab', 'aos_readonly')):
        self.roles, self.statements = set(roles), []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.statements.append((query, params))
        result = ((1,) if params and params[0] in self.roles else None) if 'pg_roles' in str(query) else (0,)
        return type('Cursor', (), {'fetchone': lambda _self: result})()


class Root:
    """A disposable state root laid out like the live core's /data/agentos."""

    def __init__(self, testcase):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT'))
        testcase.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / 'cluster' / 'data').mkdir(parents=True, mode=0o700)
        private(self.root / 'cluster' / 'data' / 'pg_hba.conf',
                'local all all trust\nhost all all all reject\nhost replication all all reject\n')
        self.local = {
            'version': 1, 'runtime_role': 'aos_runtime',
            'data_dir': str(self.root / 'cluster' / 'data'), 'blobs_dir': str(self.root / 'blobs'),
            'dsn_file': str(private(self.root / 'runtime.dsn',
                                    f'user=aos_runtime dbname=postgres host={self.root}/cluster port=5432')),
            'backup_dsn_file': str(private(self.root / 'admin.dsn',
                                           f'host={self.root}/cluster dbname=postgres port=5432 user=aos_restore_ab'))}
        private(self.root / 'postgres.json', json.dumps(self.local))

    def prepare(self, **kwargs):
        conn = Recorder()
        with patch('psycopg.connect', side_effect=AssertionError('no real connection')):
            result = ext.prepare(self.root, host=HOST, connect=lambda *a, **k: conn, **kwargs)
        return conn, result

    def activate(self):
        """What cutover does to the files: the staged external selection becomes postgres.json."""
        self.prepare()
        staged = (self.root / ext.STAGED_CONFIG).read_text()
        private(self.root / 'postgres.json', staged)
        return json.loads(staged)

    def passwords(self):
        return {role: ext.passfile_password(self.root / f'{role}.pgpass', user)
                for role, user in (('runtime', 'aos_runtime'), ('admin', 'aos_restore_ab'),
                                   ('readonly', 'aos_readonly'))}


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.state = Root(self)
        self.root = self.state.root

    def test_local_mode_has_no_external_block(self):
        self.assertIsNone(ext.settings({}))
        self.assertIsNone(ext.settings({'mode': 'local'}))
        with self.assertRaisesRegex(ValueError, 'mode is not external'):
            ext.settings({'external': {'host': HOST}})
        with self.assertRaisesRegex(ValueError, 'local or external'):
            ext.settings({'mode': 'remote'})

    def test_external_block_shape_is_refused_when_inconsistent(self):
        config = self.state.activate()
        good = config['external']
        self.assertEqual(ext.settings(config, self.root)['host'], HOST)
        cases = [({'host': '/data/agentos/cluster'}, 'socket path'), ({'port': 0}, 'port'),
                 ({'sslmode': 'disable'}, 'sslmode'), ({'sslmode': 'prefer'}, 'sslmode'),
                 ({'sslmode': 'verify-full'}, 'sslrootcert'),
                 ({'passfiles': {'runtime': good['passfiles']['runtime']}}, 'passfiles'),
                 ({'passfiles': {**good['passfiles'], 'admin': '/tmp/admin.pgpass'}}, 'inside the state root'),
                 ({'passfiles': {**good['passfiles'], 'admin': 'admin.pgpass'}}, 'absolute')]
        for change, message in cases:
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, message):
                ext.settings({**config, 'external': {**good, **change}}, self.root)
        with self.assertRaisesRegex(ValueError, 'needs an external block'):
            ext.settings({'mode': 'external'})

    def test_each_role_dsn_is_tcp_tls_channel_bound_with_its_own_passfile(self):
        config = self.state.activate()
        external = ext.settings(config, self.root)
        for role, key, user in (('runtime', 'dsn_file', 'aos_runtime'),
                                ('admin', 'backup_dsn_file', 'aos_restore_ab')):
            from psycopg.conninfo import conninfo_to_dict
            params = conninfo_to_dict(Path(config[key]).read_text().strip())
            self.assertEqual(params, {
                'host': HOST, 'port': '5432', 'dbname': 'postgres', 'user': user,
                'sslmode': 'require', 'channel_binding': 'require',
                'passfile': str(self.root / f'{role}.pgpass'), 'connect_timeout': '10',
                'target_session_attrs': 'primary'})
        with self.assertRaisesRegex(ValueError, 'password'):
            ext.conninfo(external, 'runtime', 'aos_runtime', password='x')
        verified = ext.conninfo({**external, 'sslmode': 'verify-full', 'sslrootcert': '/data/ca.crt'},
                                'admin', 'aos_restore_ab')
        self.assertIn('sslrootcert=/data/ca.crt', verified)

    def test_local_mode_dsn_files_stay_as_they_were(self):
        before = {name: (self.root / name).read_text() for name in ('runtime.dsn', 'admin.dsn', 'postgres.json')}
        self.state.prepare()
        after = {name: (self.root / name).read_text() for name in before}
        self.assertEqual(before, after)
        self.assertIsNone(ext.validate(json.loads(after['postgres.json']), self.root))

    def test_validate_refuses_drift_password_in_dsn_and_open_passfiles(self):
        config = self.state.activate()
        self.assertEqual(ext.validate(config, self.root)['port'], 5432)
        runtime = Path(config['dsn_file'])
        original = runtime.read_text()
        for text, message in ((original.strip() + ' password=secret', 'must not carry a password'),
                              (original.replace('sslmode=require', 'sslmode=disable'), 'sslmode'),
                              (original.replace('channel_binding=require', 'channel_binding=disable'),
                               'channel_binding'),
                              (original.replace(HOST, '/data/agentos/cluster'), 'host')):
            private(runtime, text)
            with self.subTest(text=message), self.assertRaisesRegex(ValueError, message):
                ext.validate(config, self.root)
        private(runtime, original)
        (self.root / 'admin.pgpass').chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'admin password file'):
            ext.validate(config, self.root)
        (self.root / 'admin.pgpass').unlink()
        with self.assertRaisesRegex(ValueError, 'admin password file'):
            ext.validate(config, self.root)


class SupervisorExternalModeTest(unittest.TestCase):
    def setUp(self):
        self.state = Root(self)
        self.root = self.state.root

    def test_plan_selects_the_remote_server_and_startup_refuses_inconsistency(self):
        self.state.activate()
        plan = core.make_plan(self.root)
        core.validate_plan(plan)
        self.assertEqual(plan['postgres_external'], {'host': HOST, 'port': 5432, 'dbname': 'postgres',
                                                     'user': 'aos_runtime'})
        self.assertEqual([row['name'] for row in plan['children']][0], 'postgres')
        self.assertIn('postgres', core.ESSENTIAL)
        # A plan made before the switch disagrees with the file it validates.
        stale = {**plan}
        stale.pop('postgres_external')
        with self.assertRaisesRegex(ValueError, 'disagree about the database mode'):
            core.validate_plan(stale)
        (self.root / 'runtime.pgpass').unlink()
        with self.assertRaisesRegex(ValueError, 'runtime password file'):
            core.validate_plan(core.make_plan(self.root))
        config = json.loads((self.root / 'postgres.json').read_text())
        private(self.root / 'postgres.json', json.dumps({**config, 'mode': 'local'}))
        with self.assertRaisesRegex(ValueError, 'mode is not external'):
            core.validate_plan(core.make_plan(self.root))

    def test_external_mode_never_starts_or_initializes_a_local_cluster(self):
        self.state.activate()
        plan = core.make_plan(self.root)
        core.validate_plan(plan)
        with patch.object(core.subprocess, 'run') as run, patch.object(core.os, 'execvp') as execvp:
            with self.assertRaisesRegex(ValueError, 'refusing to start a local cluster'):
                core.run_postgres(plan)
        run.assert_not_called()
        execvp.assert_not_called()
        with patch.dict(os.environ, {}, clear=False), \
                patch.object(core, 'run_postgres') as local, \
                patch.object(ext, 'run_monitor', return_value=1) as monitor:
            os.environ.pop(ext.MODE_ENV, None)
            self.assertEqual(core.run_child('postgres', plan), 1)
        local.assert_not_called()
        monitor.assert_called_once_with(plan)
        self.assertEqual(list((self.root / 'cluster' / 'data').iterdir()), [self.root / 'cluster' / 'data' / 'pg_hba.conf'])

    def test_a_child_refuses_when_the_supervisor_planned_the_other_mode(self):
        self.state.activate()
        plan = core.make_plan(self.root)
        self.assertEqual(core.child_environment(plan, 'serve')[ext.MODE_ENV], 'external')
        with patch.dict(os.environ, {ext.MODE_ENV: 'local'}), \
                patch.object(core, 'run_postgres') as local, patch.object(ext, 'run_monitor') as monitor:
            with self.assertRaisesRegex(ValueError, 'changed mode'):
                core.run_child('postgres', plan)
        local.assert_not_called()
        monitor.assert_not_called()
        local_plan = core.make_plan(Root(self).root)
        with patch.dict(os.environ, {ext.MODE_ENV: 'external'}):
            with self.assertRaisesRegex(ValueError, 'changed mode'):
                core.run_child('postgres', local_plan)

    def test_readiness_probes_the_remote_host(self):
        self.state.activate()
        plan = core.make_plan(self.root)
        child = core.Child(**plan['children'][0])
        with patch.object(core.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertTrue(core.application_ready(child, None, plan))
        argv = run.call_args.args[0]
        self.assertEqual(argv[:2], ['pg_isready', '-q'])
        self.assertEqual(argv[argv.index('-h') + 1], HOST)
        self.assertEqual(argv[argv.index('-p') + 1], '5432')
        self.assertNotIn('127.0.0.1', argv)
        local = core.make_plan(Root(self).root)
        self.assertEqual(ext.readiness_argv(local), ['pg_isready', '-h', '127.0.0.1', '-p', '5432'])

    def test_monitor_exits_after_consecutive_failures_and_resets_on_success(self):
        plan = {'postgres_external': {'host': HOST, 'port': 5432, 'dbname': 'postgres', 'user': 'aos_runtime'}}
        answers = iter([0, 1, 0, 1, 1, 1])
        run = lambda *a, **k: subprocess.CompletedProcess([], next(answers))
        lines, sleeps = [], []
        with patch.dict(os.environ, {ext.MODE_ENV: 'external'}):
            code = ext.run_monitor(plan, run=run, sleep=sleeps.append, failures=3,
                                   emit=lambda line, **_: lines.append(line))
        self.assertEqual(code, 1)
        self.assertEqual(len(sleeps), 5)
        self.assertEqual(json.loads(lines[0])['event'], 'external_postgres.unreachable')
        timeouts = iter([subprocess.TimeoutExpired('pg_isready', 1)] * 2)

        def slow(*_a, **_k):
            raise next(timeouts)
        with patch.dict(os.environ, {ext.MODE_ENV: 'external'}):
            self.assertEqual(ext.run_monitor(plan, run=slow, sleep=lambda _s: None, failures=2,
                                             emit=lambda *_a, **_k: None), 1)

    def test_listen_on_the_private_address_only_while_migrating(self):
        self.assertEqual(ext.listen_addresses({}), '127.0.0.1')
        self.assertEqual(ext.listen_addresses({ext.LISTEN_ENV: '1', 'FLY_PRIVATE_IP': '2001:db8:1:a7b::2'}),
                         '127.0.0.1,2001:db8:1:a7b::2')
        for value in ('', '8.8.8.8', 'not-an-address'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ext.listen_addresses({ext.LISTEN_ENV: '1', 'FLY_PRIVATE_IP': value})
        plan = core.make_plan(self.root)
        with patch.dict(os.environ, {ext.LISTEN_ENV: '1', 'FLY_PRIVATE_IP': '2001:db8::3'}):
            argv = core.postgres_argv(plan)
        self.assertEqual(argv[argv.index('-h') + 1], '127.0.0.1,2001:db8::3')


class CredentialTest(unittest.TestCase):
    def setUp(self):
        self.state = Root(self)
        self.root = self.state.root

    def test_prepare_sets_verifiers_never_passwords_and_prints_none(self):
        output = io.StringIO()
        conn = Recorder()
        with redirect_stdout(output), patch.object(ext, '_connect', lambda *a, **k: conn):
            self.assertEqual(ext.main(['prepare', '--state-root', str(self.root), '--host', HOST]), 0)
        passwords = self.state.passwords()
        self.assertTrue(all(passwords.values()))
        for role in ext.ROLES:
            self.assertEqual((self.root / f'{role}.pgpass').stat().st_mode & 0o777, 0o600)
        sent = ' '.join(str(statement) for statement in conn.statements)
        self.assertEqual(sent.count('SCRAM-SHA-256$4096:'), 3)
        visible = [output.getvalue(), sent, *(Path(p).read_text() for p in self.root.glob('*.dsn')),
                   *(Path(p).read_text() for p in self.root.glob('*.json'))]
        for password in passwords.values():
            for text in visible:
                self.assertNotIn(password, text)
        # A second run keeps the passwords (no rotation on retry).
        self.state.prepare()
        self.assertEqual(self.state.passwords(), passwords)

    def test_children_argv_and_environment_never_carry_a_password(self):
        self.state.activate()
        passwords = self.state.passwords()
        plan = core.make_plan(self.root)
        texts = [json.dumps(plan), json.dumps(core.child_environment(plan, 'serve')),
                 json.dumps(ext.readiness_argv(plan))]
        for password in passwords.values():
            for text in texts:
                self.assertNotIn(password, text)

    def test_readonly_login_sets_a_verifier_and_names_its_passfile(self):
        from agentos.storage import deploy_state
        config = self.state.activate()
        (self.root / 'readonly.pgpass').unlink()

        class Info:
            dsn = (f'host={HOST} port=5432 dbname=postgres user=aos_restore_ab sslmode=require '
                   f'channel_binding=require passfile={self.root}/admin.pgpass connect_timeout=5')
        conn = Recorder()
        conn.info = Info()
        conn.execute = lambda query, params=None: (conn.statements.append(query), type('C', (), {
            'fetchone': lambda _s: (True,), 'fetchall': lambda _s: []})())[1]
        target = deploy_state.readonly_login(conn, self.root / 'readonly.dsn', config)
        password = ext.passfile_password(self.root / 'readonly.pgpass', 'aos_readonly')
        self.assertTrue(password)
        dsn = target.read_text()
        self.assertIn(f'passfile={self.root}/readonly.pgpass', dsn)
        self.assertIn('user=aos_readonly', dsn)
        self.assertNotIn('password', dsn)
        rendered = ' '.join(repr(statement) for statement in conn.statements)
        self.assertIn('SCRAM-SHA-256$', rendered)
        self.assertNotIn(password, rendered)
        self.assertNotIn('PASSWORD NULL', rendered)
        # Local mode keeps the socket-only login without a password.
        conn.statements.clear()
        deploy_state.readonly_login(conn, self.root / 'readonly-local.dsn', self.state.local)
        self.assertIn("PASSWORD '), SQL('NULL')", ' '.join(repr(statement) for statement in conn.statements))

    def test_passfile_round_trip_and_privacy(self):
        path = self.root / 'odd.pgpass'
        ext.write_passfile(path, 'we:ird\\user', 'pa:ss\\word')
        self.assertEqual(ext.passfile_password(path, 'we:ird\\user'), 'pa:ss\\word')
        self.assertIsNone(ext.passfile_password(path, 'other'))
        path.chmod(0o640)
        with self.assertRaisesRegex(ValueError, 'owner-only'):
            ext.passfile_password(path, 'we:ird\\user')
        self.assertIsNone(ext.passfile_password(self.root / 'absent.pgpass', 'x'))

    def test_scram_verifier_shape(self):
        verifier = ext.scram_verifier('pencil', salt=b'\x00' * 16)
        self.assertRegex(verifier, ext.VERIFIER)
        self.assertEqual(verifier, ext.scram_verifier('pencil', salt=b'\x00' * 16))
        self.assertNotEqual(ext.scram_verifier('pencil'), ext.scram_verifier('pencil'))

    def test_replication_role_takes_only_a_verifier(self):
        conn = Recorder(roles=())
        result = ext.replication_role(self.root, ext.scram_verifier('x'), connect=lambda *a, **k: conn)
        self.assertEqual(result, {'replication_role': ext.REPLICATION_ROLE})
        self.assertIn('CREATE ROLE', repr(conn.statements[1][0]))
        for bad in ('plain-password', 'SCRAM-SHA-256$4096:abc'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'not a SCRAM'):
                ext.replication_role(self.root, bad, connect=lambda *a, **k: conn)

    def test_core_hba_gains_and_loses_one_marked_replication_line(self):
        hba = self.root / 'cluster' / 'data' / 'pg_hba.conf'
        original = hba.read_text()
        conn = Recorder()
        ext.hba_replication(self.root, '2001:db8:1:a7b:1::5', connect=lambda *a, **k: conn)
        lines = hba.read_text().splitlines()
        self.assertEqual(lines[0], f'host replication {ext.REPLICATION_ROLE} 2001:db8:1:a7b:1::5/128 '
                                   f'scram-sha-256 {ext.HBA_MARK}')
        self.assertEqual(lines[1:], original.splitlines())
        self.assertIn('SELECT pg_reload_conf()', [statement for statement, _ in conn.statements])
        ext.hba_replication(self.root, None, connect=lambda *a, **k: conn)
        self.assertEqual(hba.read_text(), original)
        with self.assertRaises(ValueError):
            ext.hba_replication(self.root, '2001:db8::/64', connect=lambda *a, **k: conn)

    def test_abandon_drops_an_idle_slot_and_the_line_but_not_a_slot_in_use(self):
        hba = self.root / 'cluster' / 'data' / 'pg_hba.conf'
        original = hba.read_text()
        ext.hba_replication(self.root, '2001:db8::5', connect=lambda *a, **k: Recorder())
        busy = Recorder()
        busy.execute = lambda query, params=None: type('C', (), {'fetchone': lambda _s: (True,)})()
        with self.assertRaisesRegex(ValueError, 'stop the database Machine'):
            ext.abandon(self.root, connect=lambda *a, **k: busy)
        self.assertNotEqual(hba.read_text(), original)
        conn = Recorder()
        self.assertEqual(ext.abandon(self.root, connect=lambda *a, **k: conn),
                         {'replication_slot': 'dropped', 'pg_hba': 'replication removed'})
        self.assertIn(('SELECT pg_drop_replication_slot(%s)', (ext.SLOT,)), conn.statements)
        self.assertEqual(hba.read_text(), original)


class DatabaseMachineTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT'))
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.data, self.conf = self.dir / 'pgdata', self.dir / 'conf'
        self.conf.mkdir()

    def test_hba_allows_scram_over_tls_from_listed_addresses_only(self):
        text = ext.db_hba(['2001:db8:1:a7b:2::9'])
        self.assertEqual(text.splitlines()[1:], [
            'local all all reject',
            f'hostssl replication {ext.REPLICATION_ROLE} 2001:db8:1:a7b:2::9/128 scram-sha-256',
            'hostssl all all 2001:db8:1:a7b:2::9/128 scram-sha-256',
            'host replication all all reject', 'host all all all reject'])
        self.assertNotIn('hostssl', ext.db_hba([]))
        self.assertEqual(ext.db_hba([], local_trust=True).splitlines()[1], 'local all all trust')
        self.assertEqual(ext.allowed_clients({ext.CLIENTS_ENV: ' 2001:db8::1, 2001:db8::2 ,'}), ['2001:db8::1', '2001:db8::2'])
        with self.assertRaises(ValueError):
            ext.db_hba(['2001:db8::/48'])

    def test_server_uses_the_core_settings_plus_tls(self):
        with patch.dict(os.environ, {'AGENTOS_POSTGRES_SHARED_BUFFERS': '2GB'}):
            argv = ext.db_server_argv(environ={'FLY_PRIVATE_IP': '2001:db8::7'})
            options = core.postgres_options()
        self.assertEqual(argv[argv.index('-h') + 1], '127.0.0.1,2001:db8::7')
        self.assertEqual(argv[-len(options):], options)
        self.assertIn('shared_buffers=2GB', argv)
        for setting in ('ssl=on', 'hba_file=/data/conf/pg_hba.conf', 'password_encryption=scram-sha-256'):
            self.assertIn(setting, argv)

    def test_database_image_copies_enough_to_build_the_server_command(self):
        """The image copies a few agentos files only; a clean interpreter must
        import the database commands and the core's settings from them."""
        import re
        import shutil
        import sys
        repo = Path(__file__).resolve().parents[1]
        dockerfile = (repo / 'containers' / 'db' / 'Dockerfile').read_text()
        copied = re.search(r'^COPY ((?:agentos/\S+\.py )+)agentos/$', dockerfile, re.M).group(1).split()
        package = self.dir / 'image' / 'agentos'
        package.mkdir(parents=True)
        for name in copied:
            shutil.copy(repo / name, package / Path(name).name)
        done = subprocess.run(
            [sys.executable, '-I', '-B', '-c',
             'import sys; sys.path.insert(0, sys.argv[1]); from agentos import external_postgres as e; '
             'print(e.db_server_argv(environ={"FLY_PRIVATE_IP": "2001:db8::7"})[0])', str(package.parent)],
            capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, 'postgres'), done.stderr)

    def test_serve_waits_for_a_finished_base_backup_and_never_runs_initdb(self):
        calls, sleeps = [], []

        def sleep(_seconds):
            sleeps.append(_seconds)
            if len(sleeps) == 1:
                self.data.mkdir()
                (self.data / 'PG_VERSION').write_text('18\n')  # a copy still in progress
            if len(sleeps) == 2:
                (self.conf / ext.READY_MARK).touch()
        with redirect_stdout(io.StringIO()):
            ext.db_serve(data=self.data, conf=self.conf, tls=self.dir, sleep=sleep,
                         execvp=lambda name, argv: calls.append(argv),
                         environ={ext.CLIENTS_ENV: '2001:db8::1', 'FLY_PRIVATE_IP': '2001:db8::7'})
        self.assertEqual(len(sleeps), 2)
        self.assertEqual(calls[0][0], 'postgres')
        self.assertNotIn('initdb', json.dumps(calls))
        self.assertIn('2001:db8::1/128', (self.conf / 'pg_hba.conf').read_text())

    def test_replication_secret_prints_only_the_verifier(self):
        out = io.StringIO()
        ext.db_replication_secret(conf=self.conf, out=out)
        password = ext.passfile_password(self.conf / 'replication.pgpass', ext.REPLICATION_ROLE)
        self.assertRegex(out.getvalue().strip(), ext.VERIFIER)
        self.assertNotIn(password, out.getvalue())
        again = io.StringIO()
        ext.db_replication_secret(conf=self.conf, out=again)
        self.assertEqual(ext.passfile_password(self.conf / 'replication.pgpass', ext.REPLICATION_ROLE), password)

    def test_base_backup_refuses_a_non_empty_directory_and_keeps_the_password_out_of_argv(self):
        with self.assertRaisesRegex(ValueError, 'db-replication-secret'):
            ext.db_basebackup('2001:db8::5', data=self.data, conf=self.conf, run=lambda *a, **k: None)
        ext.db_replication_secret(conf=self.conf, out=io.StringIO())
        password = ext.passfile_password(self.conf / 'replication.pgpass', ext.REPLICATION_ROLE)
        seen = []

        def run(argv, env, check):
            seen.append((argv, env))
            self.data.mkdir()
            (self.data / 'postgresql.auto.conf').write_text('')
        self.assertEqual(ext.db_basebackup('2001:db8::5', data=self.data, conf=self.conf, run=run)['slot'], ext.SLOT)
        argv, env = seen[0]
        self.assertNotIn(password, json.dumps([argv, env]))
        self.assertEqual(env['PGPASSFILE'], str(self.conf / 'replication.pgpass'))
        auto = (self.data / 'postgresql.auto.conf').read_text()
        self.assertIn("primary_slot_name = 'agentos_db'", auto)
        self.assertNotIn(password, auto)
        self.assertTrue((self.data / 'standby.signal').exists() and (self.conf / ext.READY_MARK).exists())
        with self.assertRaisesRegex(ValueError, 'not empty'):
            ext.db_basebackup('2001:db8::5', data=self.data, conf=self.conf, run=run)


if __name__ == '__main__':
    unittest.main()
