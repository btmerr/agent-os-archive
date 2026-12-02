"""External PostgreSQL: the core's database on its own Fly Machine.

postgres.json selects the mode. Without ``"mode"`` (or with ``"local"``) the
core supervisor runs the cluster in ``data_dir`` as its ``postgres`` child, as
before. With ``"mode": "external"`` and an ``"external"`` block::

    "external": {"host": "agentos-db.internal", "port": 5432, "dbname": "postgres",
                 "sslmode": "require",
                 "passfiles": {"runtime": "/data/agentos/runtime.pgpass",
                               "admin": "/data/agentos/admin.pgpass",
                               "readonly": "/data/agentos/readonly.pgpass"}}

the supervisor never starts or initializes a local cluster. Its ``postgres``
child only watches the remote server with ``pg_isready`` and exits non-zero
when the server stays unreachable, so the existing restart and ESSENTIAL
handling still apply. Every DSN file names the remote host over TCP with TLS,
SCRAM channel binding and a ``passfile``.

Passwords live only in owner-only libpq password files. They never appear in
a DSN string, an environment variable, argv, a log line or the graph. A role
password is generated on the machine that keeps it; the database receives only
its SCRAM verifier (as psql's ``\\password`` does).

TLS choice: Fly's private network is WireGuard-encrypted between hosts, so
TLS adds defence in depth, not the main protection. The database Machine uses
a self-signed certificate, so clients use ``sslmode=require`` with
``channel_binding=require``: SCRAM-SHA-256-PLUS binds the exchange to the TLS
channel, so a man in the middle without the role's verifier cannot complete
the login even though the certificate is not checked against a CA.
``verify-full`` with ``sslrootcert`` stays available.

This module imports only the standard library at module level: the database
image runs its ``db-*`` commands without the agentos dependencies.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import time

MODES = ('local', 'external')
ROLES = ('runtime', 'admin', 'readonly')
SSLMODES = ('require', 'verify-ca', 'verify-full')
REPLICATION_ROLE = 'aos_replication'
SLOT = 'agentos_db'
HBA_MARK = '# agentos-external-postgres replication'
#: The supervisor tells each child which mode it planned; a child whose own
#: plan disagrees (postgres.json changed under a running supervisor) refuses.
MODE_ENV = 'AGENTOS_POSTGRES_MODE'
#: Migration only: the local cluster also listens on the Machine's private
#: address so the database Machine can stream from it (fly deploy -e).
LISTEN_ENV = 'AGENTOS_POSTGRES_LISTEN_PRIVATE'
MONITOR_INTERVAL, MONITOR_FAILURES = 5.0, 6
STAGED_CONFIG, LOCAL_BACKUP = 'postgres.external.json', 'postgres.local.json'
HOST = re.compile(r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}')
DBNAME = re.compile(r'[A-Za-z0-9_]{1,63}')
VERIFIER = re.compile(r'SCRAM-SHA-256\$[0-9]{4,7}:[A-Za-z0-9+/=]{4,64}\$[A-Za-z0-9+/=]{44}:[A-Za-z0-9+/=]{44}')


class ExternalConfigError(ValueError):
    """postgres.json selects an inconsistent database; the message names keys, never values."""


# ---------------------------------------------------------------- settings

def mode(config):
    value = config.get('mode', 'local')
    if value not in MODES:
        raise ExternalConfigError('postgres.json mode must be local or external')
    return value


def settings(config, root=None):
    """The validated external block, or None in local mode."""
    external = config.get('external')
    if mode(config) == 'local':
        if external is not None:
            raise ExternalConfigError('postgres.json has an external block but mode is not external')
        return None
    if not isinstance(external, dict):
        raise ExternalConfigError('postgres.json mode external needs an external block')
    host, port = external.get('host'), external.get('port', 5432)
    if not isinstance(host, str) or not HOST.fullmatch(host):
        raise ExternalConfigError('external.host must be a host name or address, never a socket path')
    if type(port) is not int or not 1 <= port <= 65535:
        raise ExternalConfigError('external.port is invalid')
    dbname = external.get('dbname', 'postgres')
    if not isinstance(dbname, str) or not DBNAME.fullmatch(dbname):
        raise ExternalConfigError('external.dbname is invalid')
    sslmode = external.get('sslmode', 'require')
    if sslmode not in SSLMODES:
        raise ExternalConfigError('external.sslmode must be require, verify-ca or verify-full')
    rootcert = external.get('sslrootcert')
    if (sslmode != 'require') != (rootcert is not None):
        raise ExternalConfigError('external.sslrootcert goes with verify-ca or verify-full only')
    files = external.get('passfiles')
    if not isinstance(files, dict) or set(files) != set(ROLES):
        raise ExternalConfigError('external.passfiles must name runtime, admin and readonly')
    for name, value in [*files.items(), *([('sslrootcert', rootcert)] if rootcert else [])]:
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ExternalConfigError(f'external {name} path must be absolute')
        if root is not None and name != 'sslrootcert' and not _inside(value, root):
            raise ExternalConfigError(f'external {name} password file must be inside the state root')
    return {'host': host, 'port': port, 'dbname': dbname, 'sslmode': sslmode,
            'sslrootcert': rootcert, 'passfiles': dict(files)}


def _inside(value, root):
    return Path(os.path.abspath(value)).is_relative_to(Path(os.path.abspath(root)))


def _quote(value):
    value = str(value)
    if value and not re.search(r"[\s'\\]", value):
        return value
    return "'" + value.replace('\\', '\\\\').replace("'", "\\'") + "'"


def conninfo_params(external, role, user, **extra):
    """libpq parameters for one role: TCP, TLS, channel binding, its own password file."""
    params = {'host': external['host'], 'port': str(external['port']), 'dbname': external['dbname'],
              'user': user, 'sslmode': external['sslmode'], 'channel_binding': 'require',
              'passfile': external['passfiles'][role], 'connect_timeout': '10',
              # A standby (hot standby) refuses: nothing writes to a server in recovery.
              'target_session_attrs': 'primary'}
    if external.get('sslrootcert'):
        params['sslrootcert'] = external['sslrootcert']
    params.update({key: str(value) for key, value in extra.items()})
    if 'password' in params:
        raise ExternalConfigError('a DSN never carries a password')
    return params


def conninfo(external, role, user, **extra):
    return ' '.join(f'{key}={_quote(value)}' for key, value in conninfo_params(
        external, role, user, **extra).items())


def private_file(path):
    """True when path is a regular, owner-only file this user owns (never a symlink)."""
    try:
        metadata = os.lstat(path)
    except OSError:
        return False
    return (stat.S_ISREG(metadata.st_mode) and not metadata.st_mode & 0o077
            and metadata.st_uid == os.getuid())


def _read_private(path):
    if not private_file(path):
        raise ExternalConfigError(f'{Path(path).name} must be an owner-only regular file')
    return Path(path).read_text(encoding='utf-8')


def _parse(text):
    from psycopg.conninfo import conninfo_to_dict
    return conninfo_to_dict(text.strip())


def validate(config, root):
    """Refuse an external selection whose DSN files or password files disagree with it."""
    external = settings(config, root)
    if external is None:
        return None
    for role, key in (('runtime', 'dsn_file'), ('admin', 'backup_dsn_file')):
        if not isinstance(config.get(key), str):
            raise ExternalConfigError(f'postgres.json {key} is required in external mode')
        params = _parse(_read_private(config[key]))
        if 'password' in params:
            raise ExternalConfigError(f'{key} must not carry a password; use its passfile')
        expected = conninfo_params(external, role, params.get('user', ''))
        drift = sorted(name for name, value in expected.items() if params.get(name) != value)
        if drift:
            raise ExternalConfigError(f'{key} disagrees with the external block: {", ".join(drift)}')
        if not private_file(external['passfiles'][role]):
            raise ExternalConfigError(f'external {role} password file must be an owner-only regular file')
    readonly = Path(external['passfiles']['readonly'])
    if (readonly.exists() or readonly.is_symlink()) and not private_file(readonly):
        raise ExternalConfigError('external readonly password file must be an owner-only regular file')
    return external


# ------------------------------------------------------- supervisor hooks

def _load(path):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def plan_fields(config_path):
    """Plan keys for make_plan: the remote target in external mode, nothing otherwise."""
    data = _load(config_path)
    external = data.get('external')
    if data.get('mode') != 'external' or not isinstance(external, dict):
        return {}
    return {'postgres_external': {'host': external.get('host'), 'port': external.get('port', 5432),
                                  'dbname': external.get('dbname', 'postgres'),
                                  'user': data.get('runtime_role') or 'aos_runtime'}}


def validate_plan(plan):
    """validate_plan's external check: the plan and postgres.json select the same database."""
    path = Path(plan['paths']['postgres_config'])
    data = _load(path) if path.exists() else {}
    if path.exists() and not data:
        raise ExternalConfigError('postgres.json is unreadable')
    external = validate(data, plan['state_root'])
    if (external is None) != (plan.get('postgres_external') is None):
        raise ExternalConfigError('plan and postgres.json disagree about the database mode')
    if external is not None:
        target = plan['postgres_external']
        if (target['host'], target['port'], target['dbname']) != (
                external['host'], external['port'], external['dbname']):
            raise ExternalConfigError('plan and postgres.json disagree about the external database')


def selected(plan):
    return bool(plan.get('postgres_external'))


def mode_name(plan):
    return 'external' if selected(plan) else 'local'


def require_same_mode(plan, environ=None):
    """A child refuses when the supervisor planned the other mode."""
    planned = (os.environ if environ is None else environ).get(MODE_ENV)
    if planned is not None and planned != mode_name(plan):
        raise ExternalConfigError('postgres.json changed mode under a running supervisor; restart the core')


def require_local(plan):
    """Never start or initialize a local cluster while external mode is selected."""
    if selected(plan):
        raise ExternalConfigError('external mode is selected; refusing to start a local cluster')


def readiness_argv(plan):
    target = plan.get('postgres_external')
    if not target:
        return ['pg_isready', '-h', '127.0.0.1', '-p', str(plan['postgres_port'])]
    # A named role and database match the server's scram line; the probe stops
    # at the password request, which the server does not log.
    return ['pg_isready', '-q', '-t', '1', '-h', target['host'], '-p', str(target['port']),
            '-U', target['user'], '-d', f"dbname={target['dbname']} sslmode=require"]


def ready(plan, run=subprocess.run, timeout=5):
    try:
        return run(readiness_argv(plan), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=timeout, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def run_monitor(plan, *, run=subprocess.run, sleep=time.sleep, interval=MONITOR_INTERVAL,
                failures=MONITOR_FAILURES, emit=print):
    """The external-mode ``postgres`` child: watch the remote server, start nothing.

    It exits 1 after ``failures`` consecutive failed probes, so the
    supervisor's restart policy and ESSENTIAL handling apply as for a local
    cluster that crashed.
    """
    require_same_mode(plan)
    target = plan['postgres_external']
    missed = 0
    while True:
        missed = 0 if ready(plan, run) else missed + 1
        if missed >= failures:
            emit(json.dumps({'event': 'external_postgres.unreachable', 'host': target['host'],
                             'port': target['port'], 'probes': missed}), flush=True)
            return 1
        sleep(interval)


def listen_addresses(environ=None):
    """127.0.0.1, plus the Machine's private IPv6 address only while migrating."""
    environ = os.environ if environ is None else environ
    if environ.get(LISTEN_ENV) != '1':
        return '127.0.0.1'
    try:
        address = ipaddress.ip_address(environ.get('FLY_PRIVATE_IP', ''))
    except ValueError:
        raise ExternalConfigError(f'{LISTEN_ENV}=1 needs a private FLY_PRIVATE_IP') from None
    if not address.is_private:
        raise ExternalConfigError(f'{LISTEN_ENV}=1 needs a private FLY_PRIVATE_IP')
    return f'127.0.0.1,{address}'


# ------------------------------------------------------------- credentials

def new_password():
    return secrets.token_urlsafe(32)


def scram_verifier(password, *, salt=None, iterations=4096):
    """PostgreSQL's SCRAM-SHA-256 verifier; the server stores this, never the password.

    ``password`` is ASCII from new_password(), so SASLprep leaves it unchanged.
    """
    salt = secrets.token_bytes(16) if salt is None else salt
    salted = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iterations)
    client = hmac.new(salted, b'Client Key', 'sha256').digest()
    server = hmac.new(salted, b'Server Key', 'sha256').digest()
    encode = lambda value: base64.b64encode(value).decode('ascii')
    return (f'SCRAM-SHA-256${iterations}:{encode(salt)}$'
            f'{encode(hashlib.sha256(client).digest())}:{encode(server)}')


def _field(value):
    return value.replace('\\', '\\\\').replace(':', '\\:')


def write_passfile(path, user, password):
    """One owner-only libpq password file line for ``user``; written atomically, never echoed."""
    path = Path(path)
    temporary = path.with_name('.' + path.name + '.tmp')
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
        stream.write(f'*:*:*:{_field(user)}:{_field(password)}\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    return path


def passfile_password(path, user):
    """The password the file holds for ``user``, or None when the file is absent."""
    if not (Path(path).exists() or Path(path).is_symlink()):
        return None
    for line in _read_private(path).splitlines():
        fields = _fields(line)
        if len(fields) == 5 and fields[3] == user:
            return fields[4]
    return None


def _fields(line):
    """Split one password file line on unescaped colons, undoing the escapes."""
    fields, current, escaped = [], [], False
    for char in line:
        if escaped:
            current.append(char)
            escaped = False
        elif char == '\\':
            escaped = True
        elif char == ':':
            fields.append(''.join(current))
            current = []
        else:
            current.append(char)
    return [*fields, ''.join(current)]


def ensure_password(path, user):
    """The kept password for ``user``, generating and storing one when the file has none."""
    password = passfile_password(path, user)
    if password is None:
        password = new_password()
        write_passfile(path, user, password)
    return password


def readonly_credential(config, user):
    """(verifier, passfile) for the read-only login in external mode; None in local mode."""
    external = settings(config or {})
    if external is None:
        return None
    path = external['passfiles']['readonly']
    return scram_verifier(ensure_password(path, user)), path


# ------------------------------------------------------ core-side commands

def _config_path(root):
    return Path(root) / 'postgres.json'


def _atomic_json(path, payload):
    path = Path(path)
    temporary = path.with_name('.' + path.name + '.tmp')
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
        stream.write(json.dumps(payload, indent=2, sort_keys=True) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _atomic_text(path, text):
    path = Path(path)
    temporary = path.with_name('.' + path.name + '.tmp')
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _local_config(root):
    config = json.loads(_read_private(_config_path(root)))
    if mode(config) != 'local':
        raise ExternalConfigError('postgres.json is not in local mode')
    return config


def _connect(dsn, **kwargs):
    import psycopg
    return psycopg.connect(dsn, autocommit=True, **kwargs)


def _connector(connect):
    """The injected connection factory, or the module's own (looked up at call time)."""
    return connect or _connect


def _user(dsn_file):
    return _parse(_read_private(dsn_file))['user']


def prepare(root, *, host, port=5432, dbname='postgres', sslmode='require', sslrootcert=None,
            connect=None):
    """Stage external mode on the core while the local cluster still serves.

    For the runtime, administration and read-only logins: keep or generate a
    password in an owner-only password file here, and set only its SCRAM
    verifier on the local primary, which streams it to the replica. Writes
    the external DSN files and postgres.external.json; postgres.json and the
    local DSN files are not touched. Prints nothing secret.
    """
    from psycopg import sql
    root = Path(root)
    config = _local_config(root)
    directory = Path(config['backup_dsn_file']).parent
    files = {role: str(directory / f'{role}.pgpass') for role in ROLES}
    staged = {**config, 'mode': 'external', 'external': {
        'host': host, 'port': port, 'dbname': dbname, 'sslmode': sslmode, 'passfiles': files,
        **({'sslrootcert': sslrootcert} if sslrootcert else {})}}
    external = settings(staged, root)
    users = {'runtime': _user(config['dsn_file']), 'admin': _user(config['backup_dsn_file']),
             'readonly': 'aos_readonly'}
    report = {}
    with _connector(connect)(_read_private(config['backup_dsn_file']).strip()) as conn:
        for role, user in users.items():
            if conn.execute('SELECT 1 FROM pg_roles WHERE rolname=%s', (user,)).fetchone() is None:
                report[role] = 'role absent; the release migration creates it'
                continue
            verifier = scram_verifier(ensure_password(files[role], user))
            conn.execute(sql.SQL('ALTER ROLE {} PASSWORD {}').format(
                sql.Identifier(user), sql.Literal(verifier)))
            report[role] = 'verifier set'
    for role, key, name in (('runtime', 'dsn_file', 'runtime-external.dsn'),
                            ('admin', 'backup_dsn_file', 'admin-external.dsn')):
        target = directory / name
        _atomic_text(target, conninfo(external, role, users[role]) + '\n')
        staged[key] = str(target)
    validate(staged, root)
    _atomic_json(root / STAGED_CONFIG, staged)
    return {'staged': str(root / STAGED_CONFIG), 'roles': report}


def replication_role(root, verifier, *, connect=None):
    """Create or update the replication login on the local primary from a SCRAM verifier."""
    from psycopg import sql
    if not VERIFIER.fullmatch(verifier):
        raise ExternalConfigError('replication verifier is not a SCRAM-SHA-256 verifier')
    config = _local_config(root)
    role = sql.Identifier(REPLICATION_ROLE)
    with _connector(connect)(_read_private(config['backup_dsn_file']).strip()) as conn:
        if conn.execute('SELECT 1 FROM pg_roles WHERE rolname=%s', (REPLICATION_ROLE,)).fetchone() is None:
            conn.execute(sql.SQL('CREATE ROLE {} LOGIN REPLICATION').format(role))
        conn.execute(sql.SQL('ALTER ROLE {} LOGIN REPLICATION NOSUPERUSER NOCREATEDB NOCREATEROLE '
                             'NOBYPASSRLS PASSWORD {}').format(role, sql.Literal(verifier)))
    return {'replication_role': REPLICATION_ROLE}


def _single_address(value):
    address = ipaddress.ip_address(value)
    return f'{address}/{address.max_prefixlen}'


def hba_replication(root, address=None, *, connect=None):
    """Allow (or, with no address, remove) the replica's replication login on the local cluster."""
    config = _local_config(root)
    path = Path(config.get('data_dir') or Path(root) / 'postgres') / 'pg_hba.conf'
    lines = [line for line in path.read_text().splitlines() if not line.endswith(HBA_MARK)]
    if address:
        lines.insert(0, f'host replication {REPLICATION_ROLE} {_single_address(address)} '
                        f'scram-sha-256 {HBA_MARK}')
    _atomic_text(path, '\n'.join(lines) + '\n')
    with _connector(connect)(_read_private(config['backup_dsn_file']).strip()) as conn:
        conn.execute('SELECT pg_reload_conf()')
        errors = conn.execute('SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL').fetchone()[0]
    if errors:
        raise ExternalConfigError('pg_hba.conf has errors after the change; the old rules still apply')
    return {'pg_hba': 'replication allowed' if address else 'replication removed'}


def abandon(root, *, connect=None):
    """Before cutover: drop the replica's slot and its pg_hba line; the local cluster serves on.

    The slot is dropped only when no replica is reading from it, so stop the
    database Machine first. Without this, a stopped replica's slot keeps WAL
    on the core volume without limit.
    """
    config = _local_config(root)
    with _connector(connect)(_read_private(config['backup_dsn_file']).strip()) as conn:
        row = conn.execute('SELECT active FROM pg_replication_slots WHERE slot_name=%s', (SLOT,)).fetchone()
        if row is not None and row[0]:
            raise ExternalConfigError('the replica is still reading the slot; stop the database Machine first')
        if row is not None:
            conn.execute('SELECT pg_drop_replication_slot(%s)', (SLOT,))
    return {'replication_slot': 'dropped' if row is not None else 'not present',
            **hba_replication(root, None, connect=connect)}


def _template1(dsn, **extra):
    from psycopg.conninfo import make_conninfo
    return make_conninfo(dsn, dbname='template1', **extra)


def _fence(conn, allow):
    """Allow or refuse new connections to every non-template database; end the open ones."""
    from psycopg import sql
    names = [row[0] for row in conn.execute(
        'SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY 1').fetchall()]
    for name in names:
        conn.execute(sql.SQL('ALTER DATABASE {} ALLOW_CONNECTIONS {}').format(
            sql.Identifier(name), sql.SQL('true' if allow else 'false')))
    if not allow:
        conn.execute('SELECT pg_terminate_backend(pid) FROM pg_stat_activity '
                     'WHERE datname IS NOT NULL AND pid<>pg_backend_pid() AND backend_type=%s',
                     ('client backend',))
    return names


def check(root, *, connect=None):
    """Before cutover: every staged login reaches the replica; report replay lag in bytes."""
    staged = json.loads(_read_private(Path(root) / STAGED_CONFIG))
    external = validate(staged, root)
    local = _local_config(root)
    logins = {}
    for role, key in (('runtime', 'dsn_file'), ('admin', 'backup_dsn_file')):
        with _connector(connect)(_read_private(staged[key]).strip(), target_session_attrs='any') as conn:
            logins[role] = {'user': conn.info.user, 'ssl': conn.pgconn.ssl_in_use,
                            'in_recovery': conn.execute('SELECT pg_is_in_recovery()').fetchone()[0]}
    with _connector(connect)(_read_private(staged['backup_dsn_file']).strip(), target_session_attrs='any') as replica, \
            _connector(connect)(_read_private(local['backup_dsn_file']).strip()) as primary:
        head = primary.execute('SELECT pg_current_wal_lsn()').fetchone()[0]
        lag = replica.execute('SELECT pg_wal_lsn_diff(%s::pg_lsn, pg_last_wal_replay_lsn())',
                              (head,)).fetchone()[0]
    return {'host': external['host'], 'logins': logins, 'replay_lag_bytes': int(lag)}


def cutover(root, *, wait_seconds=60, connect=None, sleep=time.sleep, clock=time.monotonic):
    """Fence the local cluster, wait for the replica, promote it, switch postgres.json.

    The local cluster keeps every byte; only its databases stop accepting
    connections, so nothing can write there after the switch. If the replica
    does not catch up within ``wait_seconds`` the fence is lifted and nothing
    else changes. The caller restarts the core Machine afterwards.
    """
    root = Path(root)
    staged = json.loads(_read_private(root / STAGED_CONFIG))
    validate(staged, root)
    local = _local_config(root)
    local_admin = _read_private(local['backup_dsn_file']).strip()
    remote_admin = _read_private(staged['backup_dsn_file']).strip()
    with _connector(connect)(remote_admin, target_session_attrs='any') as replica:
        if not replica.execute('SELECT pg_is_in_recovery()').fetchone()[0]:
            raise ExternalConfigError('the external server is not a replica; refusing to cut over')
    started = clock()
    with _connector(connect)(_template1(local_admin)) as primary:
        fenced = _fence(primary, False)
        head = primary.execute('SELECT pg_current_wal_lsn()').fetchone()[0]
        deadline = clock() + wait_seconds
        # template1 stays open: the fence itself streams to the replica.
        with _connector(connect)(_template1(remote_admin, target_session_attrs='any')) as replica:
            while replica.execute('SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn',
                                  (head,)).fetchone()[0] is not True:
                if clock() >= deadline:
                    _fence(primary, True)
                    raise ExternalConfigError('the replica did not catch up; the local cluster is open again')
                sleep(0.5)
            if not replica.execute('SELECT pg_promote(true, 60)').fetchone()[0]:
                raise ExternalConfigError('promotion did not finish; the local cluster stays fenced')
        with _connector(connect)(_template1(remote_admin)) as promoted:
            _fence(promoted, True)
        slot = 'not present'
        for _ in range(20):
            row = primary.execute('SELECT active FROM pg_replication_slots WHERE slot_name=%s',
                                  (SLOT,)).fetchone()
            if row is None or not row[0]:
                if row is not None:
                    primary.execute('SELECT pg_drop_replication_slot(%s)', (SLOT,))
                    slot = 'dropped'
                break
            sleep(0.5)
        else:
            slot = 'still active; harmless once the old cluster stops at the restart'
    with _connector(connect)(_read_private(staged['dsn_file']).strip()) as runtime:
        runtime.execute('SELECT txid_current()')
    _atomic_json(root / LOCAL_BACKUP, local)
    _atomic_json(_config_path(root), staged)
    return {'fenced_local_databases': fenced, 'fence_lsn': str(head), 'promoted': True,
            'replication_slot': slot, 'seconds': round(clock() - started, 1),
            'next': 'restart the core Machine now'}


def rollback(root, *, connect=None):
    """Fence the external database and select the kept local configuration again.

    Writes made on the external database after cutover stay there (fenced);
    the local cluster does not have them. The caller restarts the core
    Machine, then runs ``unfence-local``.
    """
    root = Path(root)
    local = json.loads(_read_private(root / LOCAL_BACKUP))
    if mode(local) != 'local':
        raise ExternalConfigError(f'{LOCAL_BACKUP} is not a local configuration')
    current = json.loads(_read_private(_config_path(root)))
    fenced = None
    if mode(current) == 'external':
        try:
            with _connector(connect)(_template1(_read_private(current['backup_dsn_file']).strip())) as remote:
                fenced = _fence(remote, False)
        except Exception as exc:  # an unreachable database cannot take writes either
            fenced = f'unreachable ({type(exc).__name__}); fence it before it returns'
    _atomic_json(_config_path(root), local)
    return {'external_fenced': fenced, 'next': 'restart the core Machine, then run unfence-local'}


def unfence_local(root, *, connect=None):
    """After a rollback restart: let the kept local cluster accept connections again."""
    config = _local_config(root)
    with _connector(connect)(_template1(_read_private(config['backup_dsn_file']).strip())) as conn:
        return {'opened': _fence(conn, True)}


# ------------------------------------------------- database Machine commands

DB_DATA, DB_CONF, DB_TLS = '/data/pgdata', '/data/conf', '/data/tls'
READY_MARK = 'data-ready'
CLIENTS_ENV = 'AGENTOS_DB_ALLOWED_CLIENTS'
LOCAL_TRUST_ENV = 'AGENTOS_DB_LOCAL_TRUST'


def db_hba(clients, local_trust=False):
    """pg_hba.conf for the database Machine: scram over TLS from listed addresses only.

    ``local_trust`` is the recovery switch (AGENTOS_DB_LOCAL_TRUST=1): the
    socket, reachable only from a shell on this Machine, trusts every role,
    so an operator can set new verifiers after losing the core's password files.
    """
    lines = ['# Written at every boot by agentos.external_postgres db-serve; edits are lost.',
             'local all all trust' if local_trust else 'local all all reject']
    for value in clients:
        cidr = _single_address(value)
        lines.append(f'hostssl replication {REPLICATION_ROLE} {cidr} scram-sha-256')
        lines.append(f'hostssl all all {cidr} scram-sha-256')
    lines += ['host replication all all reject', 'host all all all reject']
    return '\n'.join(lines) + '\n'


def allowed_clients(environ=None):
    value = (os.environ if environ is None else environ).get(CLIENTS_ENV, '')
    return [item.strip() for item in value.split(',') if item.strip()]


def db_server_argv(*, data=DB_DATA, conf=DB_CONF, tls=DB_TLS, port=5432, environ=None):
    """The same server settings as the core's local cluster, plus TLS and the generated pg_hba."""
    from .core_supervisor import postgres_options
    environ = os.environ if environ is None else environ
    address = ipaddress.ip_address(environ.get('FLY_PRIVATE_IP', '::1'))
    return ['postgres', '-D', str(data), '-h', f'127.0.0.1,{address}', '-p', str(port),
            '-k', str(conf), '-c', f'hba_file={conf}/pg_hba.conf', '-c', 'ssl=on',
            '-c', f'ssl_cert_file={tls}/server.crt', '-c', f'ssl_key_file={tls}/server.key',
            '-c', 'password_encryption=scram-sha-256', '-c', 'log_statement=none',
            *postgres_options()]


def db_serve(*, data=DB_DATA, conf=DB_CONF, tls=DB_TLS, sleep=time.sleep, execvp=os.execvp,
             environ=None):
    """Database Machine entry: write pg_hba, wait for a finished base backup, run PostgreSQL.

    It never runs initdb: an empty volume waits, unready, for the base
    backup, so a lost volume cannot come back as an empty database.
    """
    environ = os.environ if environ is None else environ
    clients = allowed_clients(environ)
    _atomic_text(Path(conf) / 'pg_hba.conf', db_hba(clients, environ.get(LOCAL_TRUST_ENV) == '1'))
    while not ((Path(conf) / READY_MARK).is_file() and (Path(data) / 'PG_VERSION').is_file()):
        print(json.dumps({'db': 'waiting for a base backup', 'allowed_clients': len(clients)}), flush=True)
        sleep(30)
    argv = db_server_argv(data=data, conf=conf, tls=tls, environ=environ)
    execvp(argv[0], argv)


def db_replication_secret(*, conf=DB_CONF, out=sys.stdout):
    """Keep the replication password here; print only its SCRAM verifier for the core."""
    password = ensure_password(Path(conf) / 'replication.pgpass', REPLICATION_ROLE)
    out.write(scram_verifier(password) + '\n')
    out.flush()


def db_basebackup(primary_host, *, data=DB_DATA, conf=DB_CONF, port=5432, run=subprocess.run):
    """Copy the core's cluster over the private network and configure streaming from it."""
    passfile = Path(conf) / 'replication.pgpass'
    if not private_file(passfile):
        raise ExternalConfigError('run db-replication-secret first')
    if Path(data).exists() and any(Path(data).iterdir()):
        raise ExternalConfigError('the data directory is not empty; refusing to overwrite it')
    (Path(conf) / READY_MARK).unlink(missing_ok=True)
    env = {key: value for key, value in os.environ.items() if not key.startswith('PG')}
    env['PGPASSFILE'] = str(passfile)
    run(['pg_basebackup', '-h', primary_host, '-p', str(port), '-U', REPLICATION_ROLE,
         '-D', str(data), '-X', 'stream', '-C', '-S', SLOT, '-c', 'fast', '--no-password'],
        env=env, check=True)
    primary = ' '.join(f'{key}={_quote(value)}' for key, value in {
        'host': primary_host, 'port': str(port), 'user': REPLICATION_ROLE,
        'passfile': str(passfile), 'application_name': 'agentos-db'}.items())
    with open(Path(data) / 'postgresql.auto.conf', 'a', encoding='utf-8') as stream:
        stream.write(f"\n# agentos-external-postgres standby\nprimary_conninfo = '{primary.replace(chr(39), chr(39) * 2)}'\n"
                     f"primary_slot_name = '{SLOT}'\n")
    (Path(data) / 'standby.signal').touch(mode=0o600)
    (Path(conf) / READY_MARK).touch(mode=0o600)
    return {'base_backup': 'complete', 'slot': SLOT}


# ---------------------------------------------------------------------- CLI

def main(argv=None):
    parser = argparse.ArgumentParser(prog='agentos.external_postgres', description=__doc__.split('\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('prepare', 'replication-role', 'hba-replication', 'check', 'cutover', 'rollback',
                 'unfence-local', 'abandon'):
        command = commands.add_parser(name)
        command.add_argument('--state-root', type=Path, default=Path(os.environ.get('AGENTOS_STATE_ROOT', '/data/agentos')))
        if name == 'prepare':
            command.add_argument('--host', required=True)
            command.add_argument('--port', type=int, default=5432)
            command.add_argument('--sslmode', default='require', choices=SSLMODES)
            command.add_argument('--sslrootcert')
        if name == 'hba-replication':
            group = command.add_mutually_exclusive_group(required=True)
            group.add_argument('--allow')
            group.add_argument('--remove', action='store_true')
        if name == 'cutover':
            command.add_argument('--wait-seconds', type=float, default=60)
        if name == 'replication-role':
            command.add_argument('--verifier-file', type=Path,
                                 help='read the verifier from this file instead of standard input')
    commands.add_parser('db-serve')
    commands.add_parser('db-replication-secret')
    backup = commands.add_parser('db-basebackup')
    backup.add_argument('--primary-host', required=True)
    backup.add_argument('--port', type=int, default=5432)
    args = parser.parse_args(argv)
    try:
        if args.command == 'db-serve':
            return db_serve() or 0
        if args.command == 'db-replication-secret':
            db_replication_secret()
            return 0
        if args.command == 'db-basebackup':
            result = db_basebackup(args.primary_host, port=args.port)
        elif args.command == 'prepare':
            result = prepare(args.state_root, host=args.host, port=args.port, sslmode=args.sslmode,
                             sslrootcert=args.sslrootcert)
        elif args.command == 'replication-role':
            text = args.verifier_file.read_text() if args.verifier_file else sys.stdin.read()
            # A banner line from the transport may precede it; take the verifier line only.
            found = [line.strip() for line in text.splitlines() if VERIFIER.fullmatch(line.strip())]
            result = replication_role(args.state_root, found[0] if len(found) == 1 else '')
        elif args.command == 'hba-replication':
            result = hba_replication(args.state_root, None if args.remove else args.allow)
        elif args.command == 'cutover':
            result = cutover(args.state_root, wait_seconds=args.wait_seconds)
        else:
            result = {'check': check, 'rollback': rollback, 'unfence-local': unfence_local,
                      'abandon': abandon}[
                args.command](args.state_root)
    except Exception as exc:
        # Name the failure without echoing connection strings or file contents.
        message = str(exc) if isinstance(exc, ExternalConfigError) else type(exc).__name__
        print(json.dumps({'command': args.command, 'error': message,
                          'sqlstate': getattr(exc, 'sqlstate', None)}), flush=True)
        return 1
    print(json.dumps({'command': args.command, **result}, default=str), flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
